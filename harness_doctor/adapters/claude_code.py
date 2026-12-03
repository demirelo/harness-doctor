"""Read Claude Code project JSONL files and subagent transcripts."""

from __future__ import annotations

import os

from ..errors import tool_outcome
from ..models import HookMetric, PendingCall, TurnMetric
from ..privacy import hook_label, model_label, pseudonymize
from .base import Adapter, config_root, extract_text_snippet, mapping, nonnegative_float, number, objects


HOOK_RUNS = ("hook_success", "hook_blocking_error", "hook_non_blocking_error", "hook_denied")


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
        turns = {}
        calls = {}
        completed = set()
        carried = set()
        began = set()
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
                        self.see_call(window, session, call, mapping(block.get("input")).get("skill"))
                    elif call_id in calls and calls[call_id][1].timestamp is None and ts is not None:
                        call = calls[call_id][1]
                        call.timestamp = ts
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
                    window.complete(owner, call, ts, category, message)
            elif window.contains(ts):
                if kind == "system" and subtype == "api_error":
                    session.api_errors.append(ts)
                elif kind == "system" and subtype in ("compact_boundary", "microcompact_boundary"):
                    session.compactions.append(ts)
                elif kind == "attachment" or kind in HOOK_RUNS:
                    attachment = mapping(record.get("attachment")) if kind == "attachment" else record
                    hook_type = attachment.get("type")
                    if hook_type == "hook_additional_context":
                        continue
                    if hook_type in HOOK_RUNS or "exitCode" in attachment or "durationMs" in attachment:
                        denied = hook_type != "hook_non_blocking_error" and (
                            hook_type in ("hook_blocking_error", "hook_denied")
                            or attachment.get("denied") is True or attachment.get("exitCode") in (2, "2")
                        )
                        session.hooks.append(HookMetric(ts, hook_label(attachment.get("hookEvent"), self.salt),
                                                        hook_label(attachment.get("hookName"), self.salt),
                                                        nonnegative_float(attachment.get("durationMs")), denied))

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
