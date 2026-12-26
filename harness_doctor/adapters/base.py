"""Shared JSONL reading, coverage, and event normalization."""

from __future__ import annotations

import json
import math
import os
import stat
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from ..errors import block_reason
from ..models import CollectedData, Coverage, PendingCall, Session, ToolMetric, UsageMetric
from ..privacy import LocalLabels, local_path, mcp_server, pseudonymize, run_salt, tool_label


def config_root(variable: str, default: str) -> Path:
    return Path(os.environ.get(variable) or default).expanduser()


def remote_path(value: object) -> bool:
    """Flag UNC, device, and network paths so local scans never touch them."""
    if not isinstance(value, (str, Path)):
        return True
    text = str(value)
    if "\0" in text:
        return True
    return text[:2] in ("\\\\", "//", "\\/", "/\\")


def parse_timestamp(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.timestamp()
        except (ValueError, OverflowError, OSError):
            try:
                value = float(value)
            except ValueError:
                return None
    if isinstance(value, (int, float)):
        if 1e12 < value < 253402300800000:
            value /= 1000
        if -62135596800 <= value < 253402300800:
            return float(value)
    return None


def mapping(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def objects(value: object) -> list[dict]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def number(value: object) -> int:
    try:
        return min(10**18, max(0, int(value))) if not isinstance(value, bool) else 0
    except (TypeError, ValueError, OverflowError):
        return 0


def nonnegative_float(value: object) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) and result >= 0 else None


def extract_text_snippet(content: object) -> str:
    if isinstance(content, str):
        return content[:4000]
    if isinstance(content, dict):
        for field in ("text", "message", "error", "content", "stderr", "output"):
            if isinstance(content.get(field), str) and content[field]:
                return content[field][:4000]
            if field == "error" and isinstance(content.get(field), dict):
                error = content[field]
                for key in ("message", "type"):
                    if isinstance(error.get(key), str) and error[key]:
                        return error[key][:4000]
    if isinstance(content, list):
        parts, remaining = [], 4000
        for item in content:
            if isinstance(item, (str, dict)) and (text := extract_text_snippet(item)):
                parts.append(text[:remaining])
                remaining -= len(parts[-1]) + 1
                if remaining <= 0:
                    break
        return "\n".join(parts)
    return ""


class Window:
    def __init__(self, since: float | None, until: float | None) -> None:
        self.since = since if since is not None else float("-inf")
        self.until = until if until is not None else float("inf")

    def contains(self, timestamp: float | None) -> bool:
        return timestamp is not None and self.since <= timestamp < self.until

    def pending(self, session: Session, call: PendingCall) -> None:
        if self.contains(call.timestamp):
            session.pending.append(call.timestamp)

    def complete(
        self, session: Session, call: PendingCall, timestamp: float | None, category: str | None,
        diagnostic: str = "", *, inner_nonzero_exits: int = 0, hook_call_id: str = "", result_line: int = 0,
    ) -> None:
        if self.contains(timestamp):
            elapsed = (timestamp - call.timestamp) * 1000 if call.timestamp is not None else -1
            duration = round(elapsed, 2) if 0 <= elapsed <= 900_000 else None
            if call.action is not None:
                call.action.result_line = result_line
            session.tools.append(ToolMetric(timestamp, call.name, duration, category, call.timestamp,
                                            block_reason(diagnostic, category), inner_nonzero_exits,
                                            call.process_wrapper, hook_call_id, call.action))
        elif timestamp is None or timestamp >= self.until:
            self.pending(session, call)


class Adapter:
    action_reader = None
    line_number = 0
    name: str
    pattern = "*.jsonl"
    default_roots: tuple[tuple[str, Path], ...]
    timed_kinds: tuple[str, ...]

    def __init__(self, roots: list[Path] | None = None, *, salt: str | None = None,
                 labels: LocalLabels | None = None) -> None:
        self.roots = (
            [(f"configured root {index}", Path(path).expanduser()) for index, path in enumerate(roots, 1)]
            if roots is not None else list(self.default_roots)
        )
        self.salt = run_salt() if salt is None else salt
        self.labels = labels

    def session(self, thread: object, project: object) -> Session:
        session = Session(self.thread_label(thread), "")
        self.set_project(session, project)
        return session

    def set_project(self, session: Session, project: object) -> None:
        if isinstance(project, str) and not remote_path(project) and Path(project).is_absolute():
            session.project_path = Path(project)
        elif session.project_path is not None:
            return
        session.project_hash = pseudonymize("proj", project, self.salt, 10)

    def call_label(self, name: object) -> str:
        if self.labels is not None and (server := mcp_server(name)):
            self.labels.server(server)
        return tool_label(name, self.salt)

    def thread_label(self, thread: object) -> str:
        return pseudonymize("sess", f"{self.name}:{thread}", self.salt, 10)

    def see_call(self, window: Window, session: Session, call: PendingCall, skill: object = None) -> None:
        if not window.contains(call.timestamp):
            return
        if call.name.startswith("mcp_srv_"):
            session.usage.append(UsageMetric(call.timestamp, call.name))
        elif call.name == "Skill":
            label = pseudonymize("skill", skill, self.salt, 12) if isinstance(skill, str) and skill else "skill_unknown"
            session.usage.append(UsageMetric(call.timestamp, label))

    def collect(self, since_ts: float | None = None, until_ts: float | None = None) -> CollectedData:
        return self.collect_windows(Window(since_ts, until_ts))[0]

    def collect_windows(self, *windows: Window) -> list[CollectedData]:
        coverage = Coverage([name for name, _ in self.roots])
        results = [CollectedData() for _ in windows]
        scan = Window(windows[0].since, windows[-1].until)
        seen = set()
        for name, root in self.roots:
            try:
                root.stat()
            except (FileNotFoundError, NotADirectoryError):
                continue
            except OSError:
                coverage.unreadable_files += 1
                continue
            coverage.roots_existing.append(name)

            def on_error(_error: OSError) -> None:
                coverage.unreadable_files += 1

            for directory, subdirs, files in os.walk(root, onerror=on_error):
                if self.action_reader:
                    subdirs.sort()
                for filename in sorted(files):
                    if self.pattern == "*.jsonl" and not filename.endswith(".jsonl"):
                        continue
                    if self.pattern != "*.jsonl" and filename != self.pattern:
                        continue
                    path = Path(directory, filename)
                    try:
                        coverage.files_matched += 1
                        info = path.stat()
                        identity = info.st_dev, info.st_ino
                        if identity in seen:
                            coverage.files_matched -= 1
                            continue
                        seen.add(identity)
                        if not stat.S_ISREG(info.st_mode):
                            coverage.unreadable_files += 1
                            continue
                        if info.st_mtime < scan.since - 3600:
                            coverage.files_skipped_stale += 1
                            continue
                        with path.open(encoding="utf-8", errors="replace") as stream:
                            coverage.files_scanned += 1
                            sessions = list(self.parse_file(path, self.records(stream, coverage), scan, info.st_size))
                    except (OSError, RuntimeError):
                        coverage.unreadable_files += 1
                        continue
                    for data, window in zip(results, windows):
                        projected = sessions if len(windows) == 1 else [
                            self._project(session, window) for session in sessions
                        ]
                        owner = next((session for session in projected if session.active() or any(
                            window.contains(turn.timestamp) for turn in session.identified_turns.values()
                        )), None)
                        for session in projected:
                            session.transcript_bytes = info.st_size if session is owner else 0
                            key = (self.name, session.session_hash)
                            if self.labels is not None and (session.active() or session.identified_turns):
                                project = session.project_path
                                label = self.labels.name(project.name) if project else None
                                if label:
                                    self.labels.projects[session.project_hash] = label
                                display = self.labels.sessions.setdefault(session.session_hash, {})
                                if transcript := local_path(path, self.salt):
                                    display.setdefault("transcript_path", transcript)
                            if key in data.sessions:
                                data.sessions[key].merge(session)
                            else:
                                data.sessions[key] = session
        for data, window in zip(results, windows):
            self._finish(data, window, replace(coverage))
        return results

    @staticmethod
    def _project(session: Session, window: Window) -> Session:
        return replace(
            session,
            turns=[turn for turn in session.turns if window.contains(turn.timestamp)],
            tools=[tool for tool in session.tools if window.contains(tool.timestamp)],
            pending=[timestamp for timestamp in session.pending if window.contains(timestamp)] + [
                tool.started_at for tool in session.tools
                if tool.timestamp >= window.until and window.contains(tool.started_at)
            ],
            hooks=[hook for hook in session.hooks if window.contains(hook.timestamp)],
            compactions=[ts for ts in session.compactions if window.contains(ts)],
            api_errors=[ts for ts in session.api_errors if window.contains(ts)],
            usage=[event for event in session.usage if window.contains(event.timestamp)],
            quota_samples=[sample for sample in session.quota_samples if window.contains(sample.timestamp)],
            startup_attachments={key: event for key, event in session.startup_attachments.items()
                                 if window.contains(event.timestamp)},
            identified_turns={key: replace(turn) for key, turn in session.identified_turns.items()},
        )

    def _finish(self, data: CollectedData, window: Window, coverage: Coverage) -> None:
        for session in data.sessions.values():
            for turn in session.identified_turns.values():
                session.see_turn(turn.timestamp)
                if window.contains(turn.timestamp):
                    session.turns.append(turn)
            session.identified_turns.clear()
            session.turns.sort(key=lambda turn: turn.timestamp)
            if session.first_turn_ts is not None:
                first = session.turns[0] if session.turns else None
                if first and first.timestamp == session.first_turn_ts and not session.unknown_first_turn and not first.carried_over:
                    first.is_cold_start = True
        data.sessions = {key: session for key, session in data.sessions.items() if session.active()}
        incomplete = coverage.unreadable_files or coverage.parse_warnings or coverage.invalid_timestamps
        if any(session.turns or session.tools for session in data.sessions.values()):
            coverage.status = "partial_coverage" if incomplete else "observed"
        elif incomplete:
            coverage.status = "parse_failure"
        elif coverage.files_matched:
            coverage.status = "empty_window"
        data.coverage[self.name] = coverage

    def records(self, stream, coverage: Coverage):
        for self.line_number, line in enumerate(stream, 1):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except (ValueError, RecursionError):
                if line.endswith("\n"):
                    coverage.parse_warnings += 1
                continue
            if not isinstance(record, dict):
                coverage.parse_warnings += 1
                continue
            value = record.get("created_at", record.get("timestamp"))
            timestamp = parse_timestamp(value)
            has_timestamp = "created_at" in record or "timestamp" in record
            if timestamp is None and (has_timestamp or record.get("type") in self.timed_kinds):
                coverage.invalid_timestamps += 1
            yield record, timestamp
