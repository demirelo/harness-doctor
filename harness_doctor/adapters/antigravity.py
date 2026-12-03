"""Stream Antigravity transcript.jsonl files. Native Gemini CLI chat is unsupported."""

from collections import deque
from pathlib import Path

from ..errors import classify_error, tool_outcome
from ..models import PendingCall, TurnMetric
from ..privacy import model_label
from .base import Adapter, extract_text_snippet, mapping, number, objects


class AntigravityAdapter(Adapter):
    name = "antigravity"
    timed_kinds = ("PLANNER_RESPONSE", "GENERIC", "CHECKPOINT", "ERROR_MESSAGE", "USER_INPUT", "TOOL_RESULT", "TOOL_RESPONSE")
    pattern = "transcript.jsonl"

    @property
    def default_roots(self):
        paths = ("~/.t3/userdata/providers/antigravity", "~/.gemini")
        return tuple((path, Path(path).expanduser()) for path in paths)

    def parse_file(self, path, records, window, size):
        parts = path.parts
        index = parts.index(".system_generated") if ".system_generated" in parts else 0
        session = self.session(parts[index - 1] if index else path.parent, "local")
        session.transcript_bytes = size
        pending = deque()
        result_types = ("GENERIC", "TOOL_RESULT", "TOOL_RESPONSE")
        for step, ts in records:
            if ts is not None:
                session.see(ts)
            kind = step.get("type")
            status = step.get("status")
            if kind == "PLANNER_RESPONSE":
                while pending:
                    window.pending(session, pending.popleft())
            if kind == "PLANNER_RESPONSE":
                session.see_turn(ts)
                calls = objects(step.get("tool_calls"))
                for entry in calls:
                    call = PendingCall(ts, self.call_label(entry.get("name")))
                    pending.append(call)
                    self.see_call(window, session, call, mapping(entry.get("input")).get("skill"))
                if window.contains(ts):
                    session.turns.append(TurnMetric(ts, model_label(step.get("model"), self.salt),
                                                    number(step.get("input_tokens")),
                                                    number(step.get("cache_read_tokens")),
                                                    number(step.get("cache_write_tokens")),
                                                    number(step.get("output_tokens")), len(calls)))
            elif kind == "CHECKPOINT":
                if window.contains(ts):
                    session.compactions.append(ts)
            elif kind != "USER_INPUT":
                failed = kind == "ERROR_MESSAGE" or status in ("ERROR", "INVALID", "FAILED", "FAILURE")
                progress = status in ("RUNNING", "PENDING", "QUEUED", "IN_PROGRESS")
                if pending and (failed or kind in result_types and not progress):
                    call = pending.popleft()
                    message = extract_text_snippet(step.get("error") or step.get("content"))
                    category = tool_outcome(step, message, call.name, failed=failed)
                    window.complete(session, call, ts, category, message)
                elif failed and window.contains(ts):
                    message = extract_text_snippet(step.get("error") or step.get("content"))
                    if kind == "ERROR_MESSAGE" or classify_error(message) == "network_or_api_error":
                        session.api_errors.append(ts)
        for call in pending:
            window.pending(session, call)
        return [session]
