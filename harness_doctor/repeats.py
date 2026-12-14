"""Find repeated work without retaining command text or executing recorded code."""

from __future__ import annotations

import json
import os
import re
from collections import Counter, defaultdict
from pathlib import Path

from .adapters.base import remote_path
from .models import Action, CollectedData
from .privacy import local_path, pseudonymize


PROVIDERS = ("claude-code", "codex")
SHELL_TOOLS = ("Bash", "exec_command", "shell", "shell_command")
FAMILIES = (
    (r"python[23]?(?:\.\d+)?\s+(?:-c\b|(?:-\s*)?<<)", "inline Python"),
    (r"python[23]?(?:\.\d+)?\s+-m\s+(?:unittest|pytest)(?=\s|$)|pytest(?=\s|$)", "Python tests"),
    (r"node\s+(?:-e\b|--eval\b|(?:-\s*)?<<)", "inline JavaScript"),
    (r"(?:npm|pnpm|yarn|cargo|go|forge)\s+(?:run\s+)?test(?=\s|$)", "test runner"),
    (r"git\s+status(?=\s|$)", "Git status"),
    (r"git\s+diff(?=\s|$)", "Git diff"),
    (r"git\s+log(?=\s|$)", "Git log"),
    (r"(?:grep|rg|ag)(?=\s|$)", "text search"),
    (r"(?:cat|head|tail|sed|awk|wc)(?=\s|$)", "text processing"),
    (r"(?:ls|find|fd)(?=\s|$)", "file listing"),
    (r"jq(?=\s|$)", "JSON processing"),
    (r"python[23]?(?:\.\d+)?(?=\s|$)", "Python"),
)


def _input(name: object, value: object) -> tuple[str, str | list[str]] | None:
    if name == "exec" and isinstance(value, str) and value.strip():
        family = "Codex exec with shell reference" if "tools.exec_command" in value else "Codex exec"
        return family, value
    if name not in SHELL_TOOLS and name != "js":
        return None
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            return None
    if not isinstance(value, dict):
        return None
    if name == "js":
        code = value.get("code")
        return ("JavaScript", code) if isinstance(code, str) and code.strip() else None
    command = value.get("cmd") or value.get("command")
    if isinstance(command, list) and command and all(isinstance(word, str) for word in command):
        return ("shell argv", command) if any(word.strip() for word in command) else None
    if not isinstance(command, str) or not command.strip():
        return None
    prefix = command.lstrip()
    family = next((label for pattern, label in FAMILIES if re.match(pattern, prefix)), "shell")
    return family, command


class ActionReader:
    """Opt in only during repeats. Keep local display labels outside metrics."""

    def __init__(self, salt: str, project: Path | None, search: str | None, reveal: bool):
        self.salt = salt
        self.project = project
        self.search = search
        self.reveal = reveal
        self.paths: dict[str, str] = {}

    def capture(self, path: Path, line: int, call_id: str, cwd: object, name: object, value: object) -> Action | None:
        parsed = _input(name, value)
        if parsed is None:
            return None
        family, body = parsed
        if isinstance(body, list):
            if self.search and not any(self.search in arg for arg in body):
                return None
            body = json.dumps(body, ensure_ascii=False)
        elif self.search and self.search not in body:
            return None
        project = None
        if isinstance(cwd, str) and not remote_path(cwd) and Path(cwd).is_absolute():
            project = Path(os.path.normpath(cwd))
        if project and self.project and project != self.project:
            return None
        proj = pseudonymize("proj", os.path.normcase(project), self.salt, 10) if project else ""
        source = pseudonymize("src", path, self.salt, 16)
        if self.reveal:
            for key, target in ((proj, project), (source, path)):
                if target and key not in self.paths and (label := local_path(target, self.salt)):
                    self.paths[key] = label
        return Action(proj, family, pseudonymize("input", body, self.salt, 16),
                      pseudonymize("call", call_id, self.salt, 24), source, line)


def summarize(data: CollectedData, reader: ActionReader, by: str, minimum: int, limit: int) -> dict:
    groups = defaultdict(list)
    subagents = {sid for (_, sid), session in data.sessions.items() if session.kind == "subagent"}
    seen = set()
    unknown = duplicates = 0

    def session_order(item):
        _, session = item
        first = session.first_seen_ts
        last = max((tool.timestamp for tool in session.tools), default=float("inf"))
        return (first if first is not None else float("inf"), session.kind == "subagent", last)

    for (provider, session_id), session in sorted(data.sessions.items(), key=session_order):
        for tool in session.tools:
            action = tool.action
            if action is None:
                continue
            identity = (provider, action.project_hash, action.call_hash, tool.started_at, action.input_hash)
            if identity in seen:
                duplicates += 1
                continue
            seen.add(identity)
            if not action.project_hash:
                unknown += 1
                continue
            key = action.input_hash if by == "input" else None
            groups[action.project_hash, action.family, key].append((provider, session_id, tool))

    rows = []
    for (project, family, key), items in groups.items():
        sessions = Counter(session for _, session, _ in items)
        if len(sessions) < minimum or len(items) < 2:
            continue
        row = {
            "project_hash": project, "family": family, "calls": len(items), "sessions": len(sessions),
            "subagent_sessions": len(subagents.intersection(sessions)),
            "distinct_inputs": len({tool.action.input_hash for _, _, tool in items}),
            "top_session_share_pct": round(100 * max(sessions.values()) / len(items), 1),
            "providers": dict(sorted(Counter(provider for provider, _, _ in items).items())),
            "tool_errors": sum(tool.is_error for _, _, tool in items),
            "inner_nonzero_exits": sum(tool.inner_nonzero_exits for _, _, tool in items),
        }
        if key:
            row["input_hash"] = key
        if reader.reveal:
            row["project"] = reader.paths.get(project)
            examples = []
            sampled = set()
            for provider, session, tool in sorted(items, key=lambda item: item[2].timestamp, reverse=True):
                if session in sampled:
                    continue
                sampled.add(session)
                action = tool.action
                examples.append({"provider": provider, "transcript": reader.paths.get(action.source_hash),
                                 "call_line": action.call_line, "result_line": action.result_line,
                                 "error_category": tool.error_category, "inner_nonzero_exits": tool.inner_nonzero_exits})
                if len(examples) == 2:
                    break
            row["examples"] = examples
        latest = max(tool.timestamp for _, _, tool in items)
        rows.append(((-len(sessions), -len(items), -latest, family), row))
    rows.sort(key=lambda entry: entry[0])
    return {
        "schema": "harness-doctor.repeats/1", "by": by, "min_sessions": minimum,
        "project_filtered": reader.project is not None, "search_filtered": reader.search is not None,
        "matched_calls": len(seen) - unknown, "skipped_unknown_project": unknown, "skipped_duplicates": duplicates,
        "total_groups": len(rows), "groups": [row for _, row in rows[:limit]],
    }
