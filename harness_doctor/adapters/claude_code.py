"""Read Claude Code project JSONL files and subagent transcripts."""

from __future__ import annotations

import os
from collections import defaultdict
from dataclasses import dataclass, replace

from ..errors import tool_outcome
from ..models import HookMetric, PendingCall, StartupAttachment, TurnMetric
from ..privacy import hook_label, model_label, pseudonymize
from .base import Adapter, config_root, extract_text_snippet, mapping, nonnegative_float, number, objects


HOOK_RUNS = ("hook_success", "hook_blocking_error", "hook_non_blocking_error", "hook_denied",
             "hook_error_during_execution")
STOP_EVENTS = ("Stop", "SubagentStop")


def _id(value: object) -> str:
    return value if isinstance(value, str) else ""


def _startup_attachment(attachment: dict, timestamp: float) -> StartupAttachment | None:
    kind = attachment.get("type")
    if kind == "skill_listing" and attachment.get("isInitial") is True:
        count, content = attachment.get("skillCount"), attachment.get("content")
        return StartupAttachment(
            timestamp, initial_skills=number(count) if type(count) is int and count >= 0 else None,
            skill_tokens_estimate=len(content) // 4 if isinstance(content, str) else None,
        )
    if kind == "prompt_snapshot":
        raw = attachment.get("systemPrompt")
        parts = [item for item in raw if isinstance(item, str)] if isinstance(raw, list) else []
        tools = attachment.get("tools")
        return StartupAttachment(timestamp, prompt_parts=len(parts), prompt_chars=sum(map(len, parts)),
                                 tool_definitions=len(tools) if isinstance(tools, list) else None)
    return None


def _denied(record: dict) -> bool:
    kind = record.get("type")
    return kind not in ("hook_non_blocking_error", "hook_error_during_execution") and (
        kind in ("hook_blocking_error", "hook_denied")
        or record.get("denied") is True or record.get("exitCode") in (2, "2")
    )


@dataclass(slots=True)
class StopSummary:
    timestamp: float
    event: str
    count: int
    infos: list[tuple[str, float | None, bool]]
    denials: int


def _stop_summary(record: dict, timestamp: float, event: str, salt: str) -> StopSummary:
    infos = [(pseudonymize("cmd", command, salt, 24) if (command := _id(info.get("command"))) else "",
              nonnegative_float(info.get("durationMs")), _denied(info))
             for info in objects(record.get("hookInfos"))]
    count = max(min(number(record.get("hookCount")), 10_000), len(infos))
    errors, failed = record.get("hookErrors"), record.get("failedHookErrorIndexes")
    denials = int(record.get("preventedContinuation") is True)
    if isinstance(errors, list) and isinstance(failed, list):
        # Claude indexes nonblocking failures in hookErrors. The remaining
        # entries describe blocking errors. A stop decision can overlap them.
        nonblocking = {i for i in failed if type(i) is int and 0 <= i < len(errors)}
        denials = max(denials, len(errors) - len(nonblocking))
    return StopSummary(timestamp, event, count, infos, denials)


def _stop_runs(summary: StopSummary, run_id: str, attachments: list[tuple[str, HookMetric]],
               decisions: list[HookMetric]) -> list[HookMetric]:
    runs = []
    summary_only = set()
    unmatched = attachments.copy()
    for index in range(summary.count):
        command, duration, denied = summary.infos[index] if index < len(summary.infos) else ("", None, False)
        # A Stop invocation can run the same command more than once. Match
        # each receipt once, preferring the same duration for repeated commands.
        matches = [i for i, (name, hook) in enumerate(unmatched)
                   if (command == name if command else duration is not None and duration == hook.duration_ms)]
        match = min(matches, key=lambda i: unmatched[i][1].duration_ms != duration) if matches else None
        if match is None and not command and unmatched and len(unmatched) == summary.count - index:
            match = 0
        receipt = unmatched.pop(match)[1] if match is not None else None
        if receipt is None:
            summary_only.add(index)
        if receipt and duration is None:
            duration = receipt.duration_ms
        runs.append(HookMetric(receipt.timestamp if receipt else summary.timestamp, summary.event,
                               receipt.hook_name if receipt else "unknown", duration,
                               denied or bool(receipt and receipt.denied), run_id, (run_id, index)))
    runs.extend(hook for _, hook in unmatched)
    if not runs:
        return decisions
    # A decision attachment can also describe a run in the summary.
    missing_denials = max(summary.denials, len(decisions)) - sum(hook.denied for hook in runs)
    if missing_denials > 0:
        candidates = sorted((index for index, hook in enumerate(runs) if not hook.denied),
                            key=lambda index: index not in summary_only)
        for index in candidates[:missing_denials]:
            runs[index] = replace(runs[index], denied=True)
    return runs


class ClaudeCodeAdapter(Adapter):
    name = "claude-code"
    timed_kinds = ("assistant", "user", "system", "attachment", *HOOK_RUNS)

    @property
    def default_roots(self):
        label = "$CLAUDE_CONFIG_DIR/projects" if os.environ.get("CLAUDE_CONFIG_DIR") else "~/.claude/projects"
        return ((label, config_root("CLAUDE_CONFIG_DIR", "~/.claude") / "projects"),)

    def parse_file(self, path, records, window, size):
        main = self.session(path.stem, path.parent.name)
        file_agent = path.stem.startswith("agent-") or path.parent.name == "subagents"
        if file_agent:
            main.kind = "subagent"
        main_identity = False
        sessions = {"": main}
        action_cwds = {}
        turns = {}
        calls = {}
        completed = set()
        carried = set()
        began = set()
        stop_summaries = {}
        stop_attachments = defaultdict(list)
        stop_decisions = defaultdict(list)
        seen_hook_records = set()
        file_first = None
        for index, (record, ts) in enumerate(records):
            if ts is not None:
                file_first = min(file_first, ts) if file_first is not None else ts
            group = ""
            if not file_agent and record.get("isSidechain"):
                group = str(record.get("agentId") or record.get("agent_id") or "sidechain")
            if group not in sessions:
                sessions[group] = self.session(f"{path.stem}:sidechain:{group}", path.parent.name)
                sessions[group].kind = "subagent"
            session = sessions[group]
            if not file_agent and not main_identity and record.get("sessionId"):
                main.session_hash = self.thread_label(record["sessionId"])
                main_identity = True
            if self.action_reader and "cwd" in record:
                action_cwds[group] = record["cwd"]
            if record.get("cwd"):
                self.set_project(session, record["cwd"])

            kind = record.get("type")
            msg = mapping(record.get("message"))
            subtype = record.get("subtype")
            if group not in began and (record.get("isCompactSummary") is True or kind == "summary"
                                       or kind == "system" and subtype == "compact_boundary"):
                carried.add(group)
            if kind == "assistant":
                began.add(group)
                usage = mapping(msg.get("usage"))
                incoming = number(usage.get("input_tokens"))
                cache_read = number(usage.get("cache_read_input_tokens"))
                cache_write = number(usage.get("cache_creation_input_tokens"))
                outgoing = number(usage.get("output_tokens"))
                message_id = str(msg.get("id") or "")
                blocks = objects(msg.get("content"))
                tool_blocks = [block for block in blocks if block.get("type") == "tool_use"]
                key = group, message_id or index
                if key not in turns:
                    turns[key] = TurnMetric(ts, model_label(msg.get("model"), self.salt), incoming,
                                            cache_read, cache_write, outgoing)
                turn = turns[key]
                if incoming or cache_read or cache_write or outgoing or tool_blocks:
                    turn.carried_over |= group in carried
                    carried.discard(group)
                if ts is not None:
                    turn.timestamp = min(turn.timestamp, ts) if turn.timestamp is not None else ts
                if incoming + cache_read + cache_write > turn.context_tokens:
                    turn.input_tokens, turn.cache_read_tokens, turn.cache_write_tokens = incoming, cache_read, cache_write
                turn.output_tokens = max(turn.output_tokens, outgoing)
                if turn.model == "unknown" and msg.get("model"):
                    turn.model = model_label(msg["model"], self.salt)
                for offset, block in enumerate(tool_blocks):
                    call_id = str(block.get("id") or "") or f"line-{index}-{offset}"
                    if call_id not in calls and call_id not in completed:
                        turn.tool_call_count += 1
                        call = PendingCall(ts, self.call_label(block.get("name")))
                        calls[call_id] = session, call
                    elif call_id in calls and calls[call_id][1].timestamp is None and ts is not None:
                        call = calls[call_id][1]
                        call.timestamp = ts
                    else:
                        continue
                    if self.action_reader and block.get("id") and window.contains(ts):
                        call.action = self.action_reader.capture(
                            path, self.line_number, call_id, action_cwds.get(group), call.name, block.get("input"))
                    self.see_call(window, session, call, mapping(block.get("input")).get("skill"))
            elif kind == "user":
                for block in objects(msg.get("content")):
                    if block.get("type") != "tool_result":
                        continue
                    call_id = str(block.get("tool_use_id") or "")
                    if call_id and call_id in completed:
                        continue
                    owner, call = calls.pop(call_id, (session, PendingCall(None, "unknown")))
                    if call_id:
                        completed.add(call_id)
                    message = extract_text_snippet(block.get("content"))
                    category = tool_outcome(block, message, call.name)
                    hook_call_id = (pseudonymize("call", call_id, self.salt, 24)
                                    if call_id and category == "hook_denial" else "")
                    window.complete(owner, call, ts, category, message, hook_call_id=hook_call_id,
                                    result_line=self.line_number)
            elif ts is not None:
                if kind == "system" and subtype == "stop_hook_summary":
                    raw_id = _id(record.get("toolUseID")) or _id(record.get("uuid"))
                    run_id = pseudonymize("stop", raw_id or f"{path}:{index}", self.salt, 24)
                    event = "SubagentStop" if session.kind == "subagent" else "Stop"
                    stop_summaries.setdefault((group, run_id), _stop_summary(record, ts, event, self.salt))
                elif kind == "attachment" or kind in HOOK_RUNS:
                    attachment = mapping(record.get("attachment")) if kind == "attachment" else record
                    hook_type = attachment.get("type")
                    uuid = _id(record.get("uuid"))
                    if hook_type in ("skill_listing", "prompt_snapshot") and window.contains(ts):
                        if startup := _startup_attachment(attachment, ts):
                            key = pseudonymize("attach", uuid or f"{path}:{index}", self.salt, 24)
                            session.startup_attachments.setdefault(key, startup)
                    if hook_type == "hook_additional_context":
                        continue
                    decision = hook_type == "hook_stopped_continuation"
                    if decision or hook_type in HOOK_RUNS or "exitCode" in attachment or "durationMs" in attachment:
                        identity = (pseudonymize("hook", uuid, self.salt, 24), 0) if uuid else None
                        if identity in seen_hook_records:
                            continue
                        if identity is not None:
                            seen_hook_records.add(identity)
                        event = hook_label(attachment.get("hookEvent"), self.salt)
                        raw_id = _id(attachment.get("toolUseID")) or _id(record.get("toolUseID"))
                        call_id = pseudonymize("call", raw_id, self.salt, 24) if raw_id else ""
                        hook = HookMetric(ts, event, hook_label(attachment.get("hookName"), self.salt),
                                          nonnegative_float(attachment.get("durationMs")),
                                          decision or _denied(attachment), call_id, identity)
                        if event in STOP_EVENTS and raw_id:
                            run_id = pseudonymize("stop", raw_id, self.salt, 24)
                            if decision:
                                stop_decisions[group, run_id].append(hook)
                            else:
                                command = (_id(attachment.get("command"))
                                           or _id(mapping(attachment.get("blockingError")).get("command")))
                                key = pseudonymize("cmd", command, self.salt, 24) if command else ""
                                stop_attachments[group, run_id].append((key, hook))
                        elif window.contains(ts):
                            session.hooks.append(hook)
                elif window.contains(ts) and kind == "system":
                    if subtype == "api_error":
                        session.api_errors.append(ts)
                    elif subtype in ("compact_boundary", "microcompact_boundary"):
                        session.compactions.append(ts)

        stop_groups = dict.fromkeys((*stop_summaries, *stop_attachments, *stop_decisions))
        for group, run_id in stop_groups:
            key = group, run_id
            receipts, decisions = stop_attachments.get(key, []), stop_decisions.get(key, [])
            summary = stop_summaries.get(key)
            if summary is None and receipts and decisions:
                summary = StopSummary(decisions[0].timestamp, decisions[0].hook_event, 0, [], 0)
            hooks = _stop_runs(summary, run_id, receipts, decisions) if summary else [
                *(hook for _, hook in receipts), *decisions,
            ]
            sessions[group].hooks.extend(hook for hook in hooks if window.contains(hook.timestamp))

        for (group, message_id), turn in turns.items():
            if turn.context_tokens or turn.output_tokens or turn.tool_call_count:
                session = sessions[group]
                if isinstance(message_id, str):
                    session.add_identified_turn(pseudonymize("msg", message_id, self.salt, 24), turn)
                else:
                    session.see_turn(turn.timestamp)
                    if window.contains(turn.timestamp):
                        session.turns.append(turn)
        for owner, call in calls.values():
            window.pending(owner, call)
        for group, session in sessions.items():
            if group:
                session.session_hash = self.thread_label(f"{main.session_hash}:sidechain:{group}")
            session.first_seen_ts = file_first
        return sessions.values()
