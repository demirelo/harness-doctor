"""Read Codex JSONL session and subagent logs."""

from __future__ import annotations

import json
import math
import os
import re
from collections import defaultdict, deque
from dataclasses import dataclass

from ..errors import tool_outcome
from ..models import PendingCall, QuotaSample, TurnMetric, UsageMetric
from ..privacy import mcp_server_label, model_label, plan_label
from .base import Adapter, config_root, extract_text_snippet, mapping, number


MCP_REFERENCE = re.compile(r"\bmcp__([A-Za-z0-9_-]+?)__(?=[A-Za-z0-9_])", re.IGNORECASE | re.ASCII)
MCP_UNATTRIBUTED = "mcp_unattributed"
PAIR_SECONDS = 5


@dataclass(slots=True)
class UsageRecord:
    turn: TurnMetric
    primary: bool
    response: str
    turn_id: str
    signature: tuple[int, int, int, int]
    paired: bool = False

    def can_pair(self, primary: bool, response: str, turn_id: str) -> bool:
        return (not self.paired and self.primary != primary
                and not (response and self.response and response != self.response)
                and not (turn_id and self.turn_id and turn_id != self.turn_id))


def _identity(key: str, *sources: dict) -> str:
    return next((value for source in sources if isinstance(value := source.get(key), str) and value), "")


def _mcp_references(*inputs: object) -> set[str]:
    stack = list(inputs)
    servers = set()
    while stack:
        value = stack.pop()
        if isinstance(value, str):
            if value.lstrip().startswith(("{", "[")):
                try:
                    stack.append(json.loads(value))
                    continue
                except (ValueError, RecursionError):
                    pass
            servers.update(match[1] for match in MCP_REFERENCE.finditer(value))
        elif isinstance(value, dict):
            stack.extend(value.values())
        elif isinstance(value, list):
            stack.extend(value)
    return servers


def _subagent(payload: dict) -> bool:
    for key in ("thread_source", "source"):
        source = payload.get(key)
        if isinstance(source, str) and source.lower().startswith("subagent"):
            return True
        if isinstance(source, dict) and ("subagent" in source or
                str(source.get("type", "")).lower().startswith("subagent")):
            return True
    root = payload.get("root_thread_id")
    return bool(payload.get("parent_turn_id") or payload.get("parent_thread_id") or
                payload.get("is_root") is False or number(payload.get("depth")) or
                root and payload.get("id") and root != payload["id"])


def _quota_samples(ts: float, rate_limits: dict) -> list[QuotaSample]:
    if not rate_limits:
        return []
    plan = plan_label(rate_limits.get("plan_type"))
    reached = bool(rate_limits.get("rate_limit_reached_type"))
    samples = []
    for slot in ("primary", "secondary"):
        entry = mapping(rate_limits.get(slot))
        minutes = number(entry.get("window_minutes"))
        raw_used = entry.get("used_percent")
        if minutes <= 0 or isinstance(raw_used, bool) or not isinstance(raw_used, (int, float)):
            continue
        used = float(raw_used)
        if not math.isfinite(used) or used < 0:
            continue
        raw_reset = entry.get("resets_at")
        resets_at = (
            float(raw_reset)
            if not isinstance(raw_reset, bool) and isinstance(raw_reset, (int, float))
            and math.isfinite(raw_reset) and 0 < raw_reset < 32_503_680_000
            else None
        )
        samples.append(QuotaSample(ts, minutes, used, resets_at, slot, plan, reached or used >= 100.0))
    return samples


class CodexAdapter(Adapter):
    name = "codex"
    timed_kinds = ("session_meta", "turn_context", "event_msg", "response_item", "compacted", "token_usage_record", "task_started")

    @property
    def default_roots(self):
        label = "$CODEX_HOME/sessions" if os.environ.get("CODEX_HOME") else "~/.codex/sessions"
        return ((label, config_root("CODEX_HOME", "~/.codex") / "sessions"),)

    def _call_name(self, payload: dict) -> str:
        namespace = payload.get("namespace")
        name = payload.get("name")
        if isinstance(namespace, str) and isinstance(name, str) and name:
            lower = namespace.lower()
            for prefix in ("mcp__", "mcp_"):
                if lower.startswith(prefix):
                    if server := namespace[len(prefix):]:
                        if self.labels is not None:
                            self.labels.server(server)
                        return mcp_server_label(server, self.salt)
                    break
        return self.call_label(name)

    def _see_call(self, window, session, call, payload):
        self.see_call(window, session, call)
        name = payload.get("name")
        if isinstance(name, str) and name.startswith("mcp__"):
            name = name.rsplit("__", 1)[-1]
        if name in ("exec", "js") and window.contains(call.timestamp):
            servers = _mcp_references(payload.get("arguments"), payload.get("input"))
            if self.labels is not None:
                for server in sorted(servers):
                    self.labels.server(server)
            labels = {mcp_server_label(server, self.salt) for server in servers}
            session.usage.extend(UsageMetric(call.timestamp, label) for label in sorted(labels or {MCP_UNATTRIBUTED}))

    def parse_file(self, path, records, window, size):
        session = self.session(path.stem, "unknown")
        session.transcript_bytes = size
        model = "unknown"
        declared = 0
        default_call = PendingCall(None, "unknown")
        calls = {}
        completed = set()
        last_checkpoint = None
        tool_count = 0
        observations = []
        by_response = {}
        by_turn = defaultdict(list)
        recent = deque()

        for rec, ts in records:
            if ts is not None:
                session.see(ts)
            kind = rec.get("type")
            payload = mapping(rec.get("payload"))
            subtype = payload.get("type")
            if kind == "session_meta":
                session.session_hash = self.thread_label(payload.get("id") or path.stem)
                self.set_project(session, payload.get("cwd") or "unknown")
                model = model_label(payload.get("model"), self.salt)
            elif kind == "turn_context" or subtype == "thread_settings_applied":
                settings = payload if kind == "turn_context" else mapping(payload.get("thread_settings"))
                if settings.get("model"):
                    model = model_label(settings["model"], self.salt)
            if kind in ("session_meta", "turn_context", "task_started") or subtype == "task_started":
                if _subagent(payload):
                    session.kind = "subagent"
            if subtype == "task_started" or kind == "task_started":
                declared = number(payload.get("model_context_window", rec.get("model_context_window"))) or declared
            if window.contains(ts):
                if kind == "compacted" or subtype in ("context_compacted", "compacted"):
                    if ts not in session.compactions:
                        session.compactions.append(ts)
                elif subtype in ("error", "stream_error", "api_error"):
                    session.api_errors.append(ts)

            if kind == "response_item":
                call_id = str(payload.get("call_id") or payload.get("id") or "")
                if subtype in ("function_call", "custom_tool_call"):
                    call = PendingCall(ts, self._call_name(payload))
                    if not call_id:
                        window.pending(session, call)
                        tool_count += 1
                        self._see_call(window, session, call, payload)
                    elif call_id not in calls and call_id not in completed:
                        calls[call_id] = call
                        tool_count += 1
                        self._see_call(window, session, call, payload)
                elif subtype in ("function_call_output", "custom_tool_call_output"):
                    if call_id and call_id in completed:
                        continue
                    call = calls.pop(call_id, default_call)
                    if call_id:
                        completed.add(call_id)
                    output = payload.get("output")
                    message = extract_text_snippet(output)
                    category = tool_outcome(output, message, call.name)
                    window.complete(session, call, ts, category, message)

            primary = kind == "token_usage_record"
            fallback = kind == "event_msg" and subtype == "token_count"
            if not (primary or fallback):
                continue
            if fallback and window.contains(ts):
                session.quota_samples.extend(_quota_samples(ts, mapping(payload.get("rate_limits"))))
            info = mapping(payload.get("info"))
            declared = number(info.get("model_context_window") or payload.get("model_context_window")) or declared
            usage = mapping(payload.get("usage") if primary else info.get("last_token_usage"))
            if not usage:
                continue
            response = _identity("response_id", payload, info, rec)
            turn_id = _identity("turn_id", payload, info, rec)
            if fallback:
                total = number(mapping(info.get("total_token_usage")).get("total_tokens"))
                checkpoint = turn_id, total
                if not response and total and checkpoint == last_checkpoint:
                    continue
                last_checkpoint = checkpoint
            raw_input = number(usage.get("input_tokens"))
            cached_input = number(usage.get("cached_input_tokens"))
            cache_read = min(raw_input, cached_input)
            cache_write = number(usage.get("cache_write_input_tokens"))
            output_tokens = number(usage.get("output_tokens"))
            if not (raw_input or cache_write or output_tokens):
                continue
            signature = (raw_input, cached_input, cache_write, output_tokens)
            turn = TurnMetric(ts, model_label(payload.get("model"), self.salt) if payload.get("model") else model,
                              raw_input - cache_read, cache_read, cache_write, output_tokens,
                              tool_count, declared_window=declared)
            match = by_response.get(response)
            if match is None and turn_id:
                candidates = [candidate for candidate in by_turn[turn_id]
                              if candidate.can_pair(primary, response, turn_id)]
                match = next((candidate for candidate in reversed(candidates) if candidate.signature == signature), None)
                if match is None and len(candidates) == 1:
                    match = candidates[0]
            if match is None and ts is not None:
                while recent and recent[0][0] < ts - PAIR_SECONDS:
                    recent.popleft()
                match = next((candidate for timestamp, candidate in reversed(recent)
                              if abs(ts - timestamp) <= PAIR_SECONDS and candidate.signature == signature
                              and candidate.can_pair(primary, response, turn_id)), None)
            if match is not None:
                if match.primary != primary:
                    match.paired = True
                    if primary:
                        turn.tool_call_count = match.turn.tool_call_count
                        turn.declared_window = turn.declared_window or match.turn.declared_window
                        if turn.timestamp is None:
                            turn.timestamp = match.turn.timestamp
                        match.turn = turn
                        match.primary = True
                        match.signature = signature
                    else:
                        match.turn.declared_window = match.turn.declared_window or declared
                        if match.turn.timestamp is None:
                            match.turn.timestamp = turn.timestamp
                match.response = match.response or response
            else:
                match = UsageRecord(turn, primary, response, "", signature)
                observations.append(match)
                if ts is not None:
                    recent.append((ts, match))
                tool_count = 0
            if response:
                by_response[response] = match
            if turn_id and not match.turn_id:
                match.turn_id = turn_id
                by_turn[turn_id].append(match)

        for observation in observations:
            turn = observation.turn
            session.see_turn(turn.timestamp)
            if window.contains(turn.timestamp):
                session.turns.append(turn)
        for call in calls.values():
            window.pending(session, call)
        return [session]
