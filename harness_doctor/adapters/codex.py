"""Read Codex JSONL session and subagent logs."""

from __future__ import annotations

import json
import math
import os
import re
from collections import OrderedDict, defaultdict
from dataclasses import dataclass

from ..errors import code_mode_receipts, tool_outcome
from ..models import PendingCall, QuotaSample, TurnMetric, UsageMetric
from ..privacy import mcp_server_label, model_label, plan_label
from .base import Adapter, config_root, extract_text_snippet, mapping, number


MCP_REFERENCE = re.compile(r"\bmcp__([A-Za-z0-9_-]+?)__(?=[A-Za-z0-9_])", re.IGNORECASE | re.ASCII)
MCP_UNATTRIBUTED = "mcp_unattributed"
LEGACY_PAIR_SECONDS = 5


@dataclass(slots=True)
class UsageRecord:
    turn: TurnMetric
    primary: bool
    response: str
    turn_id: str
    signature: tuple[int, int, int, int]
    order: int
    total: int
    increment: int
    scope: int
    paired: bool = False

    def can_pair(self, primary: bool, response: str, turn_id: str) -> bool:
        return (not self.paired and self.primary != primary
                and not (response and self.response and response != self.response)
                and not (turn_id and self.turn_id and turn_id != self.turn_id))


class _TurnCandidates:
    """Unpaired usage records in the order they acquired an explicit turn ID.

    Response IDs take precedence. On a response lookup miss, an incoming named
    response can only pair with anonymous records. An anonymous response can
    pair with either. Keep both views, indexed by signature and by turn alone.
    """

    def __init__(self):
        self.buckets: dict[tuple, UsageRecord | OrderedDict[int, UsageRecord]] = {}

    @staticmethod
    def _keys(record: UsageRecord):
        for anonymous_only in ((False,) if record.response else (False, True)):
            for signature in (None, record.signature):
                yield anonymous_only, signature

    def add(self, record: UsageRecord) -> None:
        for key in self._keys(record):
            bucket = self.buckets.get(key)
            if bucket is None:
                # Most turns and signatures have just one pending observation.
                self.buckets[key] = record
                continue
            if isinstance(bucket, UsageRecord):
                # Linked order avoids re-scanning deleted entries when many
                # delayed records with the same signature drain newest first.
                bucket = self.buckets[key] = OrderedDict([(bucket.order, bucket)])
            bucket[record.order] = record

    def remove(self, record: UsageRecord) -> None:
        for key in self._keys(record):
            bucket = self.buckets[key]
            if isinstance(bucket, UsageRecord):
                assert bucket is record
                del self.buckets[key]
            else:
                del bucket[record.order]
                if len(bucket) == 1:
                    self.buckets[key] = next(iter(bucket.values()))

    def find(self, response: str, signature: tuple) -> UsageRecord | None:
        anonymous_only = bool(response)
        exact = self.buckets.get((anonymous_only, signature))
        if exact is not None:
            return exact if isinstance(exact, UsageRecord) else next(reversed(exact.values()))
        candidates = self.buckets.get((anonymous_only, None))
        return candidates if isinstance(candidates, UsageRecord) else None


class _TurnIndex:
    """Index a backlog only when the opposite stream actually needs to search it."""

    def __init__(self):
        # Each stream maps turn IDs to a singleton, a pending group in registration
        # order, or a searchable group. Records can also leave via response ID.
        self.streams: tuple[dict, dict] = {}, {}

    def add(self, record: UsageRecord) -> None:
        stream = self.streams[record.primary]
        current = stream.get(record.turn_id)
        if current is None:
            stream[record.turn_id] = record
        elif isinstance(current, UsageRecord):
            stream[record.turn_id] = {current.order: current, record.order: record}
        elif isinstance(current, dict):
            current[record.order] = record
        else:
            current.add(record)

    def remove(self, record: UsageRecord) -> None:
        stream = self.streams[record.primary]
        current = stream[record.turn_id]
        if isinstance(current, UsageRecord):
            assert current is record
        elif isinstance(current, dict):
            del current[record.order]
            if current:
                return
        else:
            current.remove(record)
            if current.buckets:
                return
        del stream[record.turn_id]

    def find(self, turn_id: str, primary: bool, response: str, signature: tuple) -> UsageRecord | None:
        stream = self.streams[not primary]
        current = stream.get(turn_id)
        if current is None:
            return None
        if isinstance(current, UsageRecord):
            # Named response IDs were already resolved, leaving only anonymous
            # candidates for an incoming named response. Usage may differ.
            if response and current.response:
                return None
            return current if current.can_pair(primary, response, turn_id) else None
        if isinstance(current, dict):
            pending = current
            current = stream[turn_id] = _TurnCandidates()
            for record in pending.values():
                current.add(record)
        return current.find(response, signature)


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
        by_turn = _TurnIndex()
        checkpoints = {}
        paired_through = {True: -1, False: -1}
        counter_offset = None
        scope_offsets = {}
        last_total = {True: 0, False: 0}
        previous = None
        scope = 0
        context_turn = ""
        action_cwd = None

        for rec, ts in records:
            if ts is not None:
                session.see(ts)
            kind = rec.get("type")
            payload = mapping(rec.get("payload"))
            subtype = payload.get("type")
            if self.action_reader and kind in ("session_meta", "turn_context") and "cwd" in payload:
                action_cwd = payload["cwd"]
            if kind == "session_meta":
                session.session_hash = self.thread_label(payload.get("id") or path.stem)
                self.set_project(session, payload.get("cwd") or "unknown")
                model = model_label(payload.get("model"), self.salt)
            elif kind == "turn_context" or subtype == "thread_settings_applied":
                settings = payload if kind == "turn_context" else mapping(payload.get("thread_settings"))
                if settings.get("model"):
                    model = model_label(settings["model"], self.salt)
            if kind in ("turn_context", "task_started") or subtype == "task_started":
                active_turn = _identity("turn_id", payload, rec)
                task_start = kind == "task_started" or subtype == "task_started"
                if (active_turn and active_turn != context_turn) or (task_start and not active_turn):
                    scope += 1
                    context_turn = active_turn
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
                    name = self._call_name(payload)
                    call = PendingCall(ts, name, name if name in ("exec", "wait") else None)
                    if not call_id:
                        window.pending(session, call)
                        tool_count += 1
                        self._see_call(window, session, call, payload)
                    elif call_id not in calls and call_id not in completed:
                        if self.action_reader and window.contains(ts) and not name.startswith("mcp_srv_"):
                            custom = subtype == "custom_tool_call"
                            primary, fallback = ("input", "arguments") if custom else ("arguments", "input")
                            if custom or name != "exec":
                                call.action = self.action_reader.capture(
                                    path, self.line_number, call_id, action_cwd, payload.get("name"),
                                    payload.get(primary) or payload.get(fallback))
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
                    receipts = code_mode_receipts(output) if call.process_wrapper and window.contains(ts) else None
                    inner_exits, diagnostic = receipts if receipts is not None else (0, output)
                    message = extract_text_snippet(diagnostic)
                    category = tool_outcome(diagnostic, message, call.name)
                    window.complete(session, call, ts, category, message, inner_nonzero_exits=inner_exits,
                                    result_line=self.line_number)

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
            totals = payload.get("thread_token_usage") if primary else info.get("total_token_usage")
            total = number(mapping(totals).get("total_tokens"))
            if fallback:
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
            increment = total - last_total[primary] if total and last_total[primary] else 0
            last_total[primary] = total
            signature = (raw_input, cached_input, cache_write, output_tokens)
            turn = TurnMetric(ts, model_label(payload.get("model"), self.salt) if payload.get("model") else model,
                              raw_input - cache_read, cache_read, cache_write, output_tokens,
                              tool_count, declared_window=declared)
            match = by_response.get(response)
            if match is None and turn_id:
                match = by_turn.find(turn_id, primary, response, signature)
            if match is None:
                # Compare the streams in transcript order. Primary and fallback
                # cumulative counters can have different origins in a resumed log.
                adjusted = total + (counter_offset or 0) * (1 if primary else -1)
                confirmed = [checkpoints.get((not primary, value, signature))
                             for value in (adjusted, total) if total and value > 0]
                adjacent = (
                    previous is not None and previous.signature == signature
                    and (
                        0 < increment == previous.increment
                        or (counter_offset is None or not (total and previous.total))
                        and ts is not None and previous.turn.timestamp is not None
                        and abs(ts - previous.turn.timestamp) <= LEGACY_PAIR_SECONDS
                    )
                )
                for candidate in [*confirmed, previous if adjacent else None]:
                    if (candidate is not None and candidate.scope == scope
                            and candidate.order > paired_through[not primary]
                            and candidate.can_pair(primary, response, turn_id)):
                        match = candidate
                        break
            if match is not None:
                if match.primary != primary:
                    # Remove using the original stream, signature and response before promotion.
                    if match.turn_id and not match.paired:
                        by_turn.remove(match)
                    paired_through[match.primary] = max(paired_through[match.primary], match.order)
                    paired_through[primary] = len(observations) - 1
                    if total and match.total:
                        counter_offset = match.total - total if primary else total - match.total
                        scope_offsets[scope] = counter_offset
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
                match = UsageRecord(turn, primary, response, "", signature, len(observations), total, increment, scope)
                observations.append(match)
                if total:
                    checkpoints[primary, total, signature] = match
                tool_count = 0
            if response:
                by_response[response] = match
            if turn_id and not match.turn_id:
                match.turn_id = turn_id
                if not match.paired:
                    by_turn.add(match)
            previous = match

        dropped = set()
        if counter_offset is not None or scope_offsets:
            primaries_by_key = defaultdict(list)
            for idx, obs in enumerate(observations):
                if obs.primary and not obs.paired and obs.total:
                    primaries_by_key[(obs.scope, obs.total, obs.signature)].append(idx)
            for f_idx, obs in enumerate(observations):
                if obs.primary or obs.paired or not obs.total:
                    continue
                offset = scope_offsets.get(obs.scope, counter_offset)
                if offset is None or obs.total - offset <= 0:
                    continue
                bucket = primaries_by_key.get((obs.scope, obs.total - offset, obs.signature))
                if not bucket:
                    continue
                candidates = [p_idx for p_idx in bucket
                              if observations[p_idx].can_pair(False, obs.response, obs.turn_id)]
                if not candidates:
                    continue
                p_idx = min(candidates, key=lambda candidate_idx: abs(candidate_idx - f_idx))
                bucket.remove(p_idx)
                match = observations[p_idx]
                match.paired = True
                obs.paired = True
                match.turn.declared_window = match.turn.declared_window or obs.turn.declared_window
                match.turn.tool_call_count = match.turn.tool_call_count or obs.turn.tool_call_count
                if match.turn.timestamp is None:
                    match.turn.timestamp = obs.turn.timestamp
                match.response = match.response or obs.response
                dropped.add(f_idx)

        for idx, observation in enumerate(observations):
            if idx in dropped:
                continue
            turn = observation.turn
            session.see_turn(turn.timestamp)
            if window.contains(turn.timestamp):
                session.turns.append(turn)
        for call in calls.values():
            window.pending(session, call)
        return [session]
