"""Unit tests for Claude Code, Codex, and Antigravity telemetry adapters + strict privacy."""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path

from harness_doctor.adapters.antigravity import AntigravityAdapter
from harness_doctor.adapters.base import Window
from harness_doctor.adapters.claude_code import ClaudeCodeAdapter
from harness_doctor.adapters.codex import CodexAdapter
from harness_doctor.metrics import build_snapshot


def _iso(ts: float) -> str:
    from datetime import datetime, timezone
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")


class TestAdaptersAndPrivacy(unittest.TestCase):
    def test_claude_adapter_dedupes_streamed_chunks_and_redacts_secrets(self) -> None:
        now = time.time()
        secret_prompt = "TOP_SECRET_PROMPT_TOKEN_XYZ_999"
        secret_path = "/Users/private-alice/secret-client-repo"
        secret_cmd = "curl -H 'Authorization: Bearer SUPER_SECRET_API_KEY' https://internal.corp"

        with tempfile.TemporaryDirectory() as tmp:
            proj_dir = Path(tmp) / "private-project"
            proj_dir.mkdir()
            jsonl = proj_dir / "sess-raw-123.jsonl"
            records = [
                {
                    "type": "assistant",
                    "timestamp": _iso(now - 60),
                    "sessionId": "raw-claude-session-id-42",
                    "cwd": secret_path,
                    "isSidechain": False,
                    "message": {
                        "id": "msg_01",
                        "model": "claude-opus-4",
                        "usage": {
                            "input_tokens": 100,
                            "cache_creation_input_tokens": 5000,
                            "cache_read_input_tokens": 20000,
                            "output_tokens": 40,
                        },
                        "content": [{"type": "thinking", "text": secret_prompt}],
                    },
                },
                # Second streamed chunk with same message.id and higher output_tokens + tool_use
                {
                    "type": "assistant",
                    "timestamp": _iso(now - 59),
                    "sessionId": "raw-claude-session-id-42",
                    "cwd": secret_path,
                    "isSidechain": False,
                    "message": {
                        "id": "msg_01",
                        "model": "claude-opus-4",
                        "usage": {
                            "input_tokens": 100,
                            "cache_creation_input_tokens": 5000,
                            "cache_read_input_tokens": 20000,
                            "output_tokens": 250,
                        },
                        "content": [
                            {"type": "tool_use", "id": "tu_1", "name": "Bash", "input": {"command": secret_cmd}}
                        ],
                    },
                },
                {
                    "type": "user",
                    "timestamp": _iso(now - 57.5),
                    "sessionId": "raw-claude-session-id-42",
                    "cwd": secret_path,
                    "message": {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "tu_1",
                                "is_error": True,
                                "content": f"bash: syntax error near unexpected token while running {secret_cmd}",
                            }
                        ],
                    },
                },
                {
                    "type": "attachment",
                    "timestamp": _iso(now - 58),
                    "sessionId": "raw-claude-session-id-42",
                    "cwd": secret_path,
                    "attachment": {
                        "type": "hook_blocking_error",
                        "hookEvent": "PreToolUse",
                        "hookName": "PreToolUse:Bash",
                        "exitCode": 2,
                        "durationMs": 42,
                        "stderr": secret_cmd,
                    },
                },
            ]
            jsonl.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

            adapter = ClaudeCodeAdapter(roots=[Path(tmp)])
            data = adapter.collect(since_ts=now - 3600, until_ts=now + 10)

        # Streamed chunks must collapse to 1 turn
        self.assertEqual(len(data.turns), 1)
        turn = data.turns[0]
        self.assertEqual(turn.context_tokens, 25100)  # 100 + 5000 + 20000
        self.assertEqual(turn.output_tokens, 250)
        self.assertTrue(turn.is_cold_start)
        self.assertEqual(turn.tool_call_count, 1)

        # Tool latency and privacy-safe error classification
        self.assertEqual(len(data.tools), 1)
        tool = data.tools[0]
        self.assertTrue(tool.is_error)
        self.assertEqual(tool.error_category, "bash_parser_block")
        self.assertAlmostEqual(tool.duration_ms or 0, 1500.0, delta=5.0)

        # Hook metric captured
        self.assertEqual(len(data.hooks), 1)
        self.assertTrue(data.hooks[0].denied)
        self.assertEqual(data.hooks[0].duration_ms, 42.0)

        # Strict privacy guarantee on serialized snapshot
        snap_json = json.dumps(
            build_snapshot(data, "1h", now - 3600, now + 10, ["claude-code"])
        )
        for forbidden in (secret_prompt, secret_path, secret_cmd, "private-alice", "raw-claude-session-id-42"):
            self.assertNotIn(forbidden, snap_json)

    def test_codex_adapter_token_accounting_and_tool_errors(self) -> None:
        now = time.time()
        with tempfile.TemporaryDirectory() as tmp:
            jsonl = Path(tmp) / "codex-session.jsonl"
            records = [
                {
                    "timestamp": _iso(now - 100),
                    "type": "session_meta",
                    "payload": {"session_id": "codex-raw-99", "cwd": "/Users/secret/work"},
                },
                {
                    "timestamp": _iso(now - 95),
                    "type": "turn_context",
                    "payload": {"model": "gpt-5-codex"},
                },
                {
                    "timestamp": _iso(now - 90),
                    "type": "response_item",
                    "payload": {"type": "custom_tool_call", "call_id": "c1", "name": "exec", "input": "pytest"},
                },
                {
                    "timestamp": _iso(now - 88),
                    "type": "response_item",
                    "payload": {
                        "type": "custom_tool_call_output",
                        "call_id": "c1",
                        "output": [{"type": "text", "text": "Command exited with code 1\nAssertionError"}],
                    },
                },
                {
                    "timestamp": _iso(now - 87),
                    "type": "token_usage_record",
                    "payload": {
                        "response_id": "resp_1",
                        "usage": {
                            "input_tokens": 40000,
                            "cached_input_tokens": 35000,
                            "cache_write_input_tokens": 0,
                            "output_tokens": 300,
                            "total_tokens": 40300,
                        },
                    },
                },
            ]
            jsonl.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

            adapter = CodexAdapter(roots=[Path(tmp)])
            data = adapter.collect(since_ts=now - 3600, until_ts=now + 10)

        self.assertEqual(len(data.turns), 1)
        turn = data.turns[0]
        # Codex input_tokens includes cached_input_tokens -> uncached = 5000, context = 40000
        self.assertEqual(turn.input_tokens, 5000)
        self.assertEqual(turn.cache_read_tokens, 35000)
        self.assertEqual(turn.context_tokens, 40000)
        self.assertEqual(turn.model, "gpt-5-codex")

        self.assertEqual(len(data.tools), 1)
        self.assertTrue(data.tools[0].is_error)
        self.assertEqual(data.tools[0].error_category, "command_exit_nonzero")
        self.assertAlmostEqual(data.tools[0].duration_ms or 0, 2000.0, delta=5.0)

        snap_json = json.dumps(build_snapshot(data, "1h", now - 3600, now + 10, ["codex"]))
        self.assertNotIn("/Users/secret/work", snap_json)
        self.assertNotIn("codex-raw-99", snap_json)

    def test_antigravity_adapter_token_accounting_and_errors(self) -> None:
        now = time.time()
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp) / "brain" / "conv-secret-abc" / ".system_generated" / "logs"
            log_dir.mkdir(parents=True)
            jsonl = log_dir / "transcript.jsonl"
            records = [
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "created_at": _iso(now - 50),
                    "model": "gemini-4-neon-high",
                    "input_tokens": 2500,
                    "cache_read_tokens": 35000,
                    "output_tokens": 200,
                    "tool_calls": [{"name": "run_command", "args": {"CommandLine": "secret"}}],
                },
                {
                    "step_index": 2,
                    "type": "GENERIC",
                    "status": "ERROR",
                    "created_at": _iso(now - 49.2),
                    "error": "Permission denied on /Users/alice/private.pem",
                },
                {
                    "step_index": 3,
                    "type": "CHECKPOINT",
                    "status": "DONE",
                    "created_at": _iso(now - 40),
                },
            ]
            jsonl.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

            adapter = AntigravityAdapter(roots=[Path(tmp)])
            data = adapter.collect(since_ts=now - 3600, until_ts=now + 10)

        self.assertEqual(len(data.turns), 1)
        self.assertEqual(data.turns[0].context_tokens, 37500)  # 2500 + 35000
        self.assertEqual(len(data.tools), 1)
        self.assertTrue(data.tools[0].is_error)
        self.assertEqual(data.tools[0].error_category, "permission_denied")
        self.assertAlmostEqual(data.tools[0].duration_ms or 0, 800.0, delta=5.0)
        self.assertEqual(sum(len(session.compactions) for session in data.sessions.values()), 1)

        snap_json = json.dumps(build_snapshot(data, "1h", now - 3600, now + 10, ["antigravity"]))
        self.assertNotIn("conv-secret-abc", snap_json)
        self.assertNotIn("private.pem", snap_json)

    def test_mcp_tool_names_are_pseudonymized(self) -> None:
        from harness_doctor.privacy import tool_label

        redacted = tool_label("mcp__internal_corp_db__query_salaries", "test")
        self.assertTrue(redacted.startswith("mcp_"))
        self.assertNotIn("internal_corp", redacted)
        self.assertNotIn("salaries", redacted)
        self.assertEqual(tool_label("Bash", "test"), "Bash")


class TestWindowAccounting(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.start = 1_780_000_000
        self.end = self.start + 100

    def write(self, name, records):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")

    def test_codex_thread_and_usage_reconciliation(self):
        def record(offset, kind, **payload):
            return {"timestamp": self.start + offset, "type": kind, "payload": payload}

        def fallback(offset, total, tokens):
            return record(offset, "event_msg", type="token_count", info={
                "last_token_usage": {"input_tokens": tokens, "output_tokens": 1},
                "total_token_usage": {"total_tokens": total},
                "model_context_window": 1_000_000,
            })

        def primary(offset, key, total, tokens):
            return record(offset, "token_usage_record", response_id=key,
                          usage={"input_tokens": tokens, "output_tokens": 1},
                          thread_token_usage={"total_tokens": total})

        self.write("first.jsonl", [
            record(-20, "session_meta", id="thread-a", session_id="parent"),
            record(-18, "turn_context", model="gpt-test"),
            primary(-10, "a", 101, 100),
            fallback(-9.9, 101, 100),
            record(-1, "response_item", type="function_call", call_id="late", name="exec"),
            record(1, "response_item", type="function_call_output", call_id="late",
                   output={"exit_code": 0, "output": "permission denied"}),
            fallback(10, 201, 600_000),
            fallback(10.2, 201, 600_000),
            record(12, "response_item", type="custom_tool_call", call_id="script", name="exec"),
            record(13, "response_item", type="custom_tool_call_output", call_id="script", output="Script failed: assertion"),
            fallback(20, 401, 700_000),
            primary(20.2, "b", 401, 700_000),
            fallback(25, 402, 100),
            record(30, "response_item", type="function_call", call_id="pending", name="Read"),
            record(31, "response_item", type="function_call", call_id="beyond", name="Read"),
            record(100, "response_item", type="function_call_output", call_id="beyond", output="ok"),
        ])
        self.write("second.jsonl", [
            record(0, "session_meta", id="thread-b", session_id="parent"),
            record(1, "event_msg", type="task_started", model_context_window=1_000_000),
            primary(3, "c", 501, 800_000),
        ])
        self.write("third.jsonl", [
            record(-100, "session_meta", id="compact-thread"),
            record(7, "compacted"),
        ])
        data = CodexAdapter([self.root]).collect(self.start, self.end)
        snap = build_snapshot(data, "100s", self.start, self.end, ["codex"])
        self.assertEqual(snap["overall"]["sessions"], 3)
        self.assertEqual(snap["overall"]["cold_start_count"], 1)
        self.assertEqual(snap["overall"]["completed_tool_calls"], 2)
        self.assertEqual(snap["overall"]["pending_tool_calls"], 2)
        self.assertEqual(snap["overall"]["tool_latency_samples"], 2)
        self.assertEqual(snap["overall"]["compactions"], 1)
        self.assertEqual(snap["error_attribution"]["by_category"], {"command_exit_nonzero": 1})
        a = next(session for session in data.sessions.values() if len(session.turns) == 3)
        self.assertEqual([t.context_tokens for t in a.turns], [600_000, 700_000, 100])
        self.assertEqual([t.tool_call_count for t in a.turns], [1, 1, 0])
        self.assertEqual(a.first_seen_ts, self.start - 20)
        b = next(row for row in snap["sessions"] if row["max_context_tokens"] == 800_000)
        self.assertEqual(b["window_source"], "declared")
        self.assertEqual(b["max_context_share"], 0.8)
        total_bytes = sum(p.stat().st_size for p in self.root.glob("*.jsonl"))
        self.assertAlmostEqual(snap["overall"]["transcript_total_mb"], total_bytes / 1_000_000)

    def test_claude_hook_events_and_late_results(self):
        def event(offset, kind, **fields):
            return {"timestamp": self.start + offset, "type": kind, "sessionId": "shared", **fields}

        def assistant(offset, mid, tool_id, **fields):
            return event(offset, "assistant", message={
                "id": mid, "model": "claude-opus-5.5", "usage": {"input_tokens": 800_000},
                "content": [{"type": "tool_use", "id": tool_id, "name": "Edit"}],
            }, **fields)

        def hook(kind, **fields):
            return event(15, "attachment", attachment={
                "type": kind, "hookEvent": "PreToolUse", "hookName": "PreToolUse:mcp__private:Edit", **fields,
            })

        self.write("main.jsonl", [
            event(-30, "user"),
            assistant(-10, "main", "late"),
            event(1, "user", message={"content": [{"type": "tool_result", "tool_use_id": "late",
                                                   "is_error": True, "content": "File has not been read"}]}),
            assistant(5, "current", "pending"),
            hook("hook_additional_context", durationMs=2),
            hook("hook_non_blocking_error", exitCode=2, durationMs=9),
            hook("hook_blocking_error", exitCode=2),
            event(16, "system", subtype="api_error"),
        ])
        self.write("main/subagents/agent-1.jsonl", [assistant(1, "sub", "sub-pending", isSidechain=True)])
        data = ClaudeCodeAdapter([self.root]).collect(self.start, self.end)
        snap = build_snapshot(data, "100s", self.start, self.end, ["claude-code"])
        summary = snap["overall"]
        self.assertEqual((summary["sessions"], summary["cold_start_count"]), (2, 1))
        self.assertEqual((summary["main_cold_start_count"], summary["subagent_cold_start_count"]), (0, 1))
        self.assertEqual((summary["hook_runs"], summary["hook_denials"], summary["api_errors"]), (2, 1, 1))
        self.assertEqual((summary["completed_tool_calls"], summary["pending_tool_calls"]), (1, 2))
        self.assertEqual(summary["friction_rate"], 1)
        self.assertEqual(snap["error_attribution"]["friction_by_category"], {"edit_conflict": 1})
        self.assertTrue(all(row["window_source"] == "default" and row["max_context_share"] == 0.8
                            for row in snap["sessions"]))
        self.assertNotIn("mcp__private", repr(data.hooks))

    def test_antigravity_streams_before_next_line_and_counts_error_once(self):
        from unittest.mock import patch

        from harness_doctor.adapters.base import Window
        from harness_doctor.privacy import model_label

        adapter = AntigravityAdapter([self.root])
        def records():
            yield {"type": "PLANNER_RESPONSE", "model": "gemini-pro", "input_tokens": 700_000,
                   "tool_calls": [{"name": "run_command"}, {"name": "read_file"}]}, self.start - 1
            yield {"type": "GENERIC", "status": "RUNNING"}, self.start
            yield {"type": "SYSTEM_MESSAGE", "content": "Still processing"}, self.start + .5
            yield {"type": "ERROR_MESSAGE", "content": "Permission denied"}, self.start + 1
            yield {"type": "GENERIC", "status": "DONE"}, self.start + 2
            self.assertEqual(normalize.call_count, 0)  # The out-of-window planner emits no turn.
            yield {"type": "PLANNER_RESPONSE", "model": "gemini-pro", "input_tokens": 800_000}, self.start + 3
            self.assertEqual(normalize.call_count, 1)
            yield {"type": "CHECKPOINT"}, self.start + 4

        with patch("harness_doctor.adapters.antigravity.model_label", wraps=model_label) as normalize:
            session, = adapter.parse_file(self.root / "transcript.jsonl", records(),
                                          Window(self.start, self.end), 1024)
        self.assertEqual(len(session.tools), 2)
        self.assertEqual([tool.error_category for tool in session.tools], ["permission_denied", None])
        self.assertEqual(session.api_errors, [])
        self.assertEqual(session.first_turn_ts, self.start - 1)
        self.assertEqual(session.compactions, [self.start + 4])

    def test_error_taxonomy_uses_structured_diagnostics(self):
        from harness_doctor.errors import classify_error, tool_outcome

        for text in ("count 429", "id 502", "existing dns files"):
            self.assertEqual(classify_error(text), "other_tool_error")
        self.assertEqual(classify_error("HTTP 503"), "network_or_api_error")
        self.assertEqual(classify_error("InputValidationError: malformed"), "invalid_tool_args")
        self.assertEqual(classify_error("File has been modified since read."), "edit_conflict")
        self.assertEqual(tool_outcome({"exit_code": 1, "output": "PreToolUse hook denied"},
                                      "PreToolUse hook denied", "Bash"), "hook_denial")
        self.assertEqual(tool_outcome({"exit_code": 1, "stderr": "permission denied"}, "", "Bash"),
                         "permission_denied")
        self.assertIsNone(tool_outcome("HTTP 503 Service Unavailable", "HTTP 503 Service Unavailable", "Read"))
        self.assertIsNone(tool_outcome({"is_error": False}, "Error: HTTP 503", "Read"))
        self.assertIsNone(tool_outcome({"status": "success"}, "Error: HTTP 503", "Read"))
        self.assertEqual(tool_outcome({"status": "FAILED"}, "HTTP 503", "Read"), "network_or_api_error")
        self.assertEqual(tool_outcome("Error: timed out", "Error: timed out", "Read"), "timeout")
        wait_output = '{"timed_out":true,"status":{}}'
        self.assertIsNone(tool_outcome(wait_output, wait_output, "wait_agent"))
        self.assertIsNone(tool_outcome(wait_output, wait_output, "Read"))

    def test_harness_blocks_use_bounded_diagnostics(self):
        from harness_doctor.errors import block_reason, classify_error, tool_outcome

        cases = (
            ("Bash", "PreToolUse:Bash hook error: private command", "hook_denial", "pretooluse_hook_block"),
            ("Bash", "PostToolUse:Bash hook error", "hook_denial", "pretooluse_hook_block"),
            ("Bash", "Denied by the hook", "hook_denial", "pretooluse_hook_block"),
            ("Bash", "A variable in this command can't be checked", "bash_parser_block", "bash_var_uncheckable"),
            ("exec", "This changes directory before running a version-control command", "bash_parser_block", "bash_cd_before_vcs"),
            ("run_command", "This action requires approval", "permission_denied", "approval_required"),
            ("Bash", "Permission for this action was denied by Claude Code auto mode", "permission_denied", "auto_mode_denial"),
            ("Bash", "Auto-mode cannot determine whether this action is safe", "permission_denied", "auto_mode_denial"),
            ("Edit", "File has not been read yet", "edit_conflict", "edit_unread_file"),
            ("Edit", "File has been modified since read", "edit_conflict", "edit_stale_file"),
            ("Edit", "string to replace not found", "edit_conflict", "edit_match_failed"),
            ("Edit", "multiple occurrences", "edit_conflict", "edit_match_failed"),
            ("Edit", "hunk failed", "edit_conflict", "edit_match_failed"),
            ("Bash", "Blocked: sleep", "bash_parser_block", "blocked_guard"),
            ("Bash", "zsh: parse error", "bash_parser_block", "shell_syntax_block"),
            ("Read", "InputValidationError: invalid arguments", "invalid_tool_args", "invalid_tool_args"),
        )
        for tool, text, category, reason in cases:
            with self.subTest(reason=reason, text=text):
                text = f"<tool_use_error>\nFirst line of diagnostic\n\n{text}\n</tool_use_error>"
                self.assertEqual(tool_outcome({"is_error": True}, text, tool), category)
                self.assertEqual(block_reason(text, category), reason)
        self.assertEqual(classify_error("header\n" * 12 + "requires approval", "Bash"), "command_exit_nonzero")
        self.assertEqual(classify_error("x" * 4000 + "requires approval", "Bash"), "command_exit_nonzero")
        self.assertEqual(tool_outcome("Exit code: 1\nOutput:\nTests failed", "Exit code: 1\nOutput:\nTests failed",
                                      "Bash"), "command_exit_nonzero")
        for tool in ("wait", "wait_agent"):
            self.assertIsNone(tool_outcome('{"status":"TIMEOUT"}', '{"status":"TIMEOUT"}', tool))
            self.assertIsNone(tool_outcome({"timed_out": True}, "", tool))
            self.assertEqual(tool_outcome({"timed_out": True, "is_error": True}, "", tool), "timeout")
            self.assertEqual(tool_outcome({"status": "FAILED", "message": "Agent exited"}, "", tool), "other_tool_error")
            self.assertEqual(tool_outcome({"failed": True, "error": "Permission denied"}, "", tool), "permission_denied")
            self.assertEqual(tool_outcome({"status": "FAILED", "error": "Agent exited unexpectedly"}, "", tool),
                             "other_tool_error")

    def test_claude_counts_tool_only_hook_denials_and_skips_carried_over_starts(self):
        def assistant(offset, tokens, id, tools=None):
            return {"type": "assistant", "timestamp": self.start + offset,
                    "message": {"id": id, "model": "claude-sonnet-5-5", "usage": {"input_tokens": tokens},
                                "content": tools or []}}

        def hook_result(call_id):
            return {"type": "user", "timestamp": self.start + 15, "message": {"content": [{
                "type": "tool_result", "tool_use_id": call_id, "is_error": True,
                "content": [{"type": "text", "text": "<tool_use_error>"},
                            {"type": "text", "text": "PreToolUse:Bash hook error: private command"}],
            }]}}

        def hook_call(call_id):
            return [{"type": "tool_use", "name": "Bash", "id": call_id}]

        for index, marker in enumerate([
            {"type": "user", "isCompactSummary": True, "timestamp": self.start - 1},
            {"type": "system", "subtype": "compact_boundary", "timestamp": self.start - 1},
            {"type": "summary"},
        ]):
            self.write(f"carried-{index}.jsonl", [marker, assistant(10, 250_000, f"first-{index}"),
                                                assistant(11, 900_000, f"later-{index}")])
        for index, value in enumerate((5_000, 12_000, 24_000, 190_000)):
            call_id = f"call-{index}"
            events = [assistant(10, value, f"clean-{index}", hook_call(call_id))]
            if index == 0:
                events.append({"type": "hook_denied", "timestamp": self.start + 14, "hookEvent": "PreToolUse"})
            events.append(hook_result(call_id))
            self.write(f"clean-{index}.jsonl", events)

        data = ClaudeCodeAdapter([self.root]).collect(self.start, self.end)
        report = build_snapshot(data, "24h", self.start, self.end, ["claude-code"])
        row = report["overall"]
        self.assertEqual((row["main_cold_start_count"], row["main_cold_start_p50_context_tokens"]), (4, 18_000))
        self.assertAlmostEqual(row["main_cold_start_p90_context_tokens"], 140_200)
        self.assertEqual((row["hook_denials"], row["tool_hook_denials"], row["hook_runs"]), (4, 4, 4))
        self.assertEqual(report["error_attribution"]["top_block_reasons"], {"pretooluse_hook_block": 4})
        for session in data.sessions.values():
            if len(session.turns) == 2:
                self.assertTrue(session.turns[0].carried_over)
                self.assertFalse(session.turns[1].carried_over)
        breakdown = report["cold_start_breakdown"]["claude-code"]
        self.assertEqual(breakdown["by_model"][0]["count"], 4)
        self.assertEqual(breakdown["by_project"][0]["p50_context_tokens"], 18_000)

    def test_codex_reconciles_both_record_orders_across_tool_events(self):
        def record(offset, kind, payload, **fields):
            return {"timestamp": self.start + offset, "type": kind, "payload": payload, **fields}

        def primary(offset, tokens, response=None):
            return record(offset, "token_usage_record", {"response_id": response, "usage": {"input_tokens": tokens}})

        def fallback(offset, tokens, response=None):
            return record(offset, "event_msg", {"type": "token_count", "response_id": response,
                                                "info": {"last_token_usage": {"input_tokens": tokens}}})

        def tool(offset, name):
            return record(offset, "response_item", {"type": "function_call", "name": "Read", "call_id": name})

        self.write("subagent.jsonl", [
            record(0, "session_meta", {"thread_source": {"subagent": {"thread_spawn": {}}}}),
            primary(1, 1, "response-a"), tool(2, "a"),
            fallback(5, 999, "response-a"),
            fallback(6, 300), tool(7, "b"), primary(7.5, 300),
            fallback(8, 30, "response-b"), tool(10, "c"), primary(11, 40, "response-b"),
            primary(12, 300, "response-c"), fallback(13, 300, "response-d"),
        ])
        self.write("parent-turn.jsonl", [record(0, "session_meta", {"parent_turn_id": "different"}), primary(1, 2)])
        self.write("non-root.jsonl", [record(0, "session_meta", {"is_root": False}), primary(1, 3)])
        data = CodexAdapter([self.root]).collect(self.start, self.end)
        self.assertEqual({session.kind for session in data.sessions.values()}, {"subagent"})
        long = next(session for session in data.sessions.values() if len(session.turns) > 1)
        self.assertEqual([turn.context_tokens for turn in long.turns], [1, 300, 40, 300, 300])

    def test_codex_reconciles_adjacent_pairs_with_different_cumulative_totals(self):
        usage = {"input_tokens": 40_000, "cached_input_tokens": 35_000,
                 "cache_write_input_tokens": 500, "output_tokens": 300}
        for primary_first in (True, False):
            with self.subTest(primary_first=primary_first):
                def event(offset, kind, **payload):
                    return {"timestamp": self.start + offset, "type": kind, "payload": payload}

                pair = [
                    event(3 if primary_first else 5, "token_usage_record", model="gpt-5", usage=usage,
                          thread_token_usage={"total_tokens": 80_000}),
                    event(5 if primary_first else 3, "event_msg", type="token_count", info={
                        "last_token_usage": usage, "total_token_usage": {"total_tokens": 95_000},
                    }),
                ]
                self.write("pairs.jsonl", [
                    event(1, "response_item", type="function_call", name="Read", call_id="read"),
                    event(2, "response_item", type="function_call_output", call_id="read", output="ok"),
                    *sorted(pair, key=lambda record: record["timestamp"]),
                ])
                data = CodexAdapter([self.root]).collect(self.start, self.end)
                summary = build_snapshot(data, "100s", self.start, self.end, ["codex"])["overall"]
                self.assertEqual((summary["turns"], summary["cache_read_sum"], summary["cache_read_per_tool"]),
                                 (1, 35_000, 35_000))
                self.assertEqual((data.turns[0].model, data.turns[0].tool_call_count), ("gpt-5", 1))

    def test_codex_matches_explicit_turn_ids_and_preserves_distinct_responses(self):
        def event(offset, kind, **payload):
            return {"timestamp": self.start + offset, "type": kind, "payload": payload}

        self.write("turn-ids.jsonl", [
            event(1, "token_usage_record", turn_id="turn-a", response_id="a",
                  usage={"input_tokens": 10}),
            event(12, "event_msg", type="token_count", turn_id="turn-a",
                  info={"last_token_usage": {"input_tokens": 12}}),
            event(20, "token_usage_record", turn_id="turn-b", response_id="b",
                  usage={"input_tokens": 20}),
            event(21, "event_msg", type="token_count", turn_id="turn-b", response_id="c",
                  info={"last_token_usage": {"input_tokens": 20}}),
            event(22, "event_msg", type="token_count", turn_id="turn-c",
                  info={"last_token_usage": {"input_tokens": 20}}),
            event(25, "token_usage_record", turn_id="turn-b", response_id="c",
                  usage={"input_tokens": 30}),
            event(40, "token_usage_record", usage={"input_tokens": 40}),
            event(46, "event_msg", type="token_count", info={"last_token_usage": {"input_tokens": 40}}),
        ])
        data = CodexAdapter([self.root]).collect(self.start, self.end)
        self.assertEqual([turn.context_tokens for turn in data.turns], [10, 20, 20, 30, 40, 40])

    def test_codex_turn_order_and_replayed_response_ids(self):
        def primary(n, response, turn="t"):
            return {"timestamp": self.start + n, "type": "token_usage_record", "payload": {
                "turn_id": turn, "response_id": response, "usage": {"input_tokens": 10}}}

        def fallback(n, tokens, capacity, response=None):
            return {"timestamp": self.start + n, "type": "event_msg", "payload": {
                "type": "token_count", "turn_id": "t", "response_id": response,
                "info": {"last_token_usage": {"input_tokens": tokens}, "model_context_window": capacity}}}

        self.write("loop.jsonl", [
            primary(1, "a", None), primary(2, "b"), primary(3, "a"),
            # A acquired its turn ID last. Prefer A for the exact signature,
            # then B as the only remaining candidate despite the changed usage.
            fallback(10, 10, 100), fallback(20, 12, 200),
            fallback(21, 10, 300, "a"), fallback(22, 10, 400, "a"),
            fallback(30, 10, 500), primary(40, "c"),
        ])
        turns = CodexAdapter([self.root]).collect(self.start, self.end).turns
        self.assertEqual([(t.timestamp - self.start, t.declared_window) for t in turns],
                         [(1, 100), (2, 200), (40, 500)])

    def test_codex_delayed_identical_signatures_pair_newest_once(self):
        from unittest.mock import patch
        from harness_doctor.adapters.codex import UsageRecord

        count = 64
        usage = {"input_tokens": 100}
        records = [{"type": "token_usage_record", "timestamp": self.start + n / 2, "payload": {
            "turn_id": "loop", "response_id": f"r{n}", "usage": usage,
        }} for n in range(count)]
        records.extend({"type": "event_msg", "timestamp": self.start + 40 + n / 2, "payload": {
            "type": "token_count", "turn_id": "loop",
            "info": {"last_token_usage": usage, "model_context_window": 1000 + n},
        }} for n in range(count))
        self.write("batch.jsonl", records)
        # Detect reintroduction of a per-response history scan without a wall-clock threshold.
        with patch.object(UsageRecord, "can_pair", autospec=True, side_effect=UsageRecord.can_pair) as checks:
            turns = CodexAdapter([self.root]).collect(self.start, self.end).turns
        self.assertLessEqual(checks.call_count, 3 * len(records))
        self.assertEqual([turn.declared_window for turn in turns], list(reversed(range(1000, 1000 + count))))

    def test_codex_single_stream_never_builds_signature_views(self):
        from unittest.mock import patch
        from harness_doctor.adapters.codex import _TurnCandidates

        records = [{"timestamp": self.start + n, "type": "token_usage_record", "payload": {
            "turn_id": f"t{n}" if n < 32 else "batch", "response_id": f"r{n}",
            "usage": {"input_tokens": 10 + n}}} for n in range(64)]
        # A response-ID match removes a record from an unsearched batch, even
        # when its fallback reports a different turn ID.
        records.append({"timestamp": self.start + 70, "type": "event_msg", "payload": {
            "type": "token_count", "turn_id": "different", "response_id": "r47",
            "info": {"last_token_usage": {"input_tokens": 5}, "model_context_window": 123}}})
        self.write("primary.jsonl", records)
        with patch.object(_TurnCandidates, "_keys", side_effect=AssertionError("unnecessary index")):
            turns = CodexAdapter([self.root]).collect(self.start, self.end).turns
        self.assertEqual(len(turns), 64)
        self.assertEqual(turns[47].declared_window, 123)

    def test_codex_named_miss_counts_only_anonymous_candidates(self):
        from harness_doctor.adapters.codex import UsageRecord, _TurnIndex
        from harness_doctor.models import TurnMetric

        def record(order, response):
            return UsageRecord(TurnMetric(0, "model", 10, 0, 0, 0), True, response,
                               "t", (10, 0, 0, 0), order, 0, 0, 0)

        index = _TurnIndex()
        named, first, second = record(0, "other"), record(1, ""), record(2, "")
        mismatch = (12, 0, 0, 0)
        index.add(named)
        self.assertIsNone(index.find("t", False, "new", named.signature))
        index.add(first)
        self.assertIsNone(index.find("t", True, "", first.signature))
        self.assertIsNone(index.find("t", False, "", mismatch))
        self.assertIs(index.find("t", False, "new", mismatch), first)
        index.add(second)
        self.assertIsNone(index.find("t", False, "new", mismatch))
        self.assertIs(index.find("t", False, "new", first.signature), second)
        for item in (first, named, second):
            index.remove(item)
        self.assertIsNone(index.find("t", False, "", first.signature))

    def test_codex_checkpoint_removes_record_from_indexed_turn(self):
        records = [{"timestamp": self.start + n, "type": "token_usage_record", "payload": {
            "turn_id": "loop", "response_id": f"r{n}", "usage": {"input_tokens": n * 10},
            "thread_token_usage": {"total_tokens": total},
        }} for n, total in enumerate((10, 30, 60), 1)]
        # First search builds the index. The second receipt has no turn ID and
        # uses a checkpoint. Only the third primary can accept the new usage.
        for n, (turn, tokens, total) in enumerate((("loop", 10, 10), (None, 20, 30), ("loop", 99, 60)), 1):
            records.append({"timestamp": self.start + n * 10, "type": "event_msg", "payload": {
                "type": "token_count", "turn_id": turn, "info": {
                    "last_token_usage": {"input_tokens": tokens}, "total_token_usage": {"total_tokens": total},
                    "model_context_window": n * 100,
                }}})
        self.write("checkpoints.jsonl", records)
        turns = CodexAdapter([self.root]).collect(self.start, self.end).turns
        self.assertEqual([(t.input_tokens, t.declared_window) for t in turns], [(10, 100), (20, 200), (30, 300)])

    def test_codex_index_matches_linear_turn_search(self):
        from random import Random
        from unittest.mock import patch

        class LinearIndex:
            def __init__(self):
                self.items = []

            def add(self, record):
                self.items.append(record)

            def remove(self, record):
                pass  # can_pair filters already paired records

            def find(self, turn_id, primary, response, signature):
                eligible = [x for x in self.items if x.turn_id == turn_id and x.can_pair(primary, response, turn_id)]
                return next((x for x in reversed(eligible) if x.signature == signature),
                            eligible[0] if len(eligible) == 1 else None)

        rng = Random(17)
        records = []
        for n in range(500):
            primary = rng.choice([True, False])
            usage = {"input_tokens": rng.randrange(1, 9), "output_tokens": rng.randrange(1, 3)}
            payload = {"turn_id": rng.choice(["a", "a", "b", None]),
                       "response_id": rng.choice([None, f"r{n}", f"r{rng.randrange(50)}"])}
            if primary:
                payload["usage"] = usage
            else:
                payload.update(type="token_count", info={"last_token_usage": usage,
                                                         "model_context_window": 1000 + n})
            records.append({"timestamp": self.start + n / 5, "payload": payload,
                            "type": "token_usage_record" if primary else "event_msg"})
        self.write("mixed.jsonl", records)
        adapter = CodexAdapter([self.root], salt="fixture")
        windows = Window(self.start, self.start + 50), Window(self.start + 50, self.end)
        with patch("harness_doctor.adapters.codex._TurnIndex", LinearIndex):
            expected = adapter.collect_windows(*windows)
        self.assertEqual(adapter.collect_windows(*windows), expected)

    def test_codex_delayed_checkpoints_keep_primary_date_and_distinct_repeated_usage(self):
        midnight = (self.start // 86400 + 1) * 86400
        usage = {"input_tokens": 200, "cached_input_tokens": 160, "output_tokens": 5}

        def event(offset, kind, **payload):
            return {"timestamp": midnight + offset, "type": kind, "payload": payload}

        def primary(offset, turn, total):
            return event(offset, "token_usage_record", turn_id=turn, response_id=f"r{offset}", usage=usage,
                         thread_token_usage={"total_tokens": total})

        def fallback(offset, total):
            return event(offset, "event_msg", type="token_count", info={
                "last_token_usage": usage, "total_token_usage": {"total_tokens": total},
            })

        self.write("delayed.jsonl", [
            event(-90, "turn_context", turn_id="a"),
            primary(-80, "a", 10_200), fallback(-79, 200),
            primary(-6, "a", 10_400),
            event(-5, "response_item", type="function_call", name="exec", call_id="tool"),
            event(39, "response_item", type="function_call_output", call_id="tool", output="ok"),
            fallback(40, 400), fallback(41, 400),
            event(42, "turn_context", turn_id="b"),
            fallback(43, 600),  # A fallback-only response with the same usage.
            event(44, "turn_context", turn_id="c"),
            fallback(45, 800), primary(70, "c", 10_800),
            primary(71, "c", 11_000),
            fallback(82, 1_200),  # The cumulative step skips the unmatched primary.
        ])
        before, after = CodexAdapter([self.root]).collect_windows(
            Window(midnight - 100, midnight), Window(midnight, midnight + 100),
        )
        self.assertEqual([turn.timestamp - midnight for turn in before.turns], [-80, -6])
        self.assertEqual([turn.timestamp - midnight for turn in after.turns], [43, 70, 71, 82])
        self.assertEqual(sum(turn.cache_read_tokens for turn in before.turns), 320)
        self.assertEqual(after.turns[0].tool_call_count, 1)

    def test_claude_stop_summaries_merge_attachments_and_count_blocking_errors(self):
        def event(offset, kind, **fields):
            return {"timestamp": self.start + offset, "type": kind, "sessionId": "session", **fields}

        def attachment(offset, kind, **fields):
            return event(offset, "attachment", attachment={"type": kind, "hookEvent": "Stop",
                                                           "toolUseID": "stop-run", **fields})

        summary = event(5, "system", subtype="stop_hook_summary", toolUseID="stop-run", hookCount=4,
                        hookInfos=[{"command": "hidden-hook-command", "durationMs": 40},
                                   {"command": "hidden-hook-command"}, {"command": "other-command"}],
                        hookErrors=["private-nonblocking-detail", "private-blocking-detail", "second-block"],
                        failedHookErrorIndexes=[0], preventedContinuation=True)
        self.write("hooks.jsonl", [
            attachment(-1, "hook_success", command="hidden-hook-command", durationMs=40),
            attachment(2, "hook_non_blocking_error", command="hidden-hook-command", durationMs=5, exitCode=1),
            attachment(3, "hook_stopped_continuation"),
            summary, summary,
            event(9, "user", message={"content": [{"type": "tool_result", "tool_use_id": "different-tool",
                                                   "is_error": True, "content": "PreToolUse hook error"}]}),
        ])
        before, after = ClaudeCodeAdapter([self.root]).collect_windows(
            Window(self.start - 5, self.start), Window(self.start, self.end),
        )
        self.assertEqual(len(before.hooks), 1)
        self.assertFalse(before.hooks[0].denied)
        self.assertEqual(len(after.hooks), 3)
        data = ClaudeCodeAdapter([self.root]).collect(self.start - 5, self.end)
        report = build_snapshot(data, "105s", self.start - 5, self.end, ["claude-code"])
        row = report["overall"]
        self.assertEqual((row["stop_hook_runs"], row["hook_runs"], row["hook_denials"]), (4, 5, 3))
        self.assertEqual((row["stop_hook_denials"], row["stop_hook_duration_ms_sum"]), (2, 45.0))
        self.assertEqual((row["hook_latency_samples"], row["hook_latency_p50_ms"]), (2, 22.5))
        self.assertAlmostEqual(row["hook_denial_rate"], .6)
        self.assertNotIn("hidden-hook-command", repr(data.hooks))
        self.assertNotIn("private-blocking-detail", json.dumps(report))

    def test_codex_code_mode_receipts_measure_inner_exits_separately(self):
        def item(offset, subtype, call_id, **payload):
            return {"timestamp": self.start + offset, "type": "response_item",
                    "payload": {"type": subtype, "call_id": call_id, **payload}}

        def block(value):
            return {"type": "input_text", "text": value if isinstance(value, str) else json.dumps(value)}

        receipt = {"chunk_id": "private-chunk", "exit_code": 1, "output": "permission denied private stdout",
                   "wall_time_seconds": .01, "original_token_count": 4}
        header = block("Script completed\nWall time 0.01 seconds\nOutput:\n")
        self.write("receipts.jsonl", [
            item(1, "function_call", "a", name="exec"),
            item(2, "function_call_output", "a", output=[header, block([
                {"status": "fulfilled", "value": receipt},
                {"status": "fulfilled", "value": {**receipt, "exit_code": 2}},
                {**receipt, "exit_code": 0, "output": json.dumps(receipt)},
                {"exit_code": 9}, {**receipt, "exit_code": True},
            ])]),
            item(3, "function_call", "b", name="wait"),
            item(4, "function_call_output", "b", output=[header, block(receipt)]),
            item(4.1, "function_call_output", "b", output=[header, block(receipt)]),
            item(5, "function_call", "c", name="exec"),
            item(6, "function_call_output", "c", output=[
                block("Script failed\nWall time 0.01 seconds\nOutput:"),
                block({**receipt, "exit_code": 0}), block("Assertion failed"),
            ]),
            item(7, "function_call", "d", name="Read"),
            item(8, "function_call_output", "d", output=[header, block(receipt)]),
        ])
        data = CodexAdapter([self.root]).collect(self.start, self.end)
        report = build_snapshot(data, "100s", self.start, self.end, ["codex"])
        attr = report["error_attribution"]
        self.assertEqual(attr["inner_nonzero_process_exits"], 3)
        self.assertEqual(attr["inner_nonzero_by_wrapper"], {"exec": 2, "wait": 1})
        self.assertEqual(attr["wrappers_with_nonzero_process_exits"], 2)
        self.assertEqual(report["overall"]["tool_errors"], 1)
        self.assertEqual(report["overall"]["friction_errors"], 0)
        self.assertNotIn("private stdout", json.dumps(report))

    def test_incomplete_final_jsonl_record_does_not_degrade_coverage(self):
        path = self.root / "live.jsonl"
        line = json.dumps({"timestamp": self.start + 1, "type": "token_usage_record",
                           "payload": {"usage": {"input_tokens": 10}}})
        adapter = CodexAdapter([self.root])
        for tail, status, warnings in (("", "observed", 0), ('\n{"timestamp":', "observed", 0),
                                       ('\n{"timestamp":\n', "partial_coverage", 1)):
            path.write_text(line + tail, encoding="utf-8")
            data = adapter.collect(self.start, self.end)
            self.assertEqual(len(data.turns), 1)
            self.assertEqual((data.coverage["codex"].status, data.coverage["codex"].parse_warnings),
                             (status, warnings))

    def test_claude_dedupes_across_files_and_uses_first_valid_chunk_time(self):
        def event(timestamp, identity, amount, sidechain=False):
            return {"timestamp": timestamp, "type": "assistant", "sessionId": "shared", "isSidechain": sidechain,
                    "message": {"id": identity, "model": "claude-opus-5-5",
                                "usage": {"input_tokens": amount}}}

        self.write("a.jsonl", [event(None, "message", 10), event(self.start + 1, "message", 1_000),
                               event(self.start + 2, "side", 100_000, True)])
        self.write("b.jsonl", [event(self.start + 3, "message", 2_000),
                               event(self.start + 4, "side", 110_000, True)])
        data = ClaudeCodeAdapter([self.root]).collect(self.start, self.end)
        summary = build_snapshot(data, "100s", self.start, self.end, ["claude-code"])["overall"]
        self.assertEqual((summary["sessions"], summary["turns"], summary["main_cold_start_count"]), (2, 2, 1))
        self.assertEqual(summary["main_cold_start_avg_context_tokens"], 2_000)
        self.assertEqual(summary["subagent_cold_start_avg_context_tokens"], 110_000)
        main = next(session for session in data.sessions.values() if session.kind == "main")
        self.assertEqual(main.turns[0].timestamp, self.start + 1)

    def test_codex_retroactively_pairs_delayed_first_pair_after_counter_offset(self):
        usage = {"input_tokens": 2_000, "cached_input_tokens": 1_500, "output_tokens": 100}
        self.write("resumed.jsonl", [
            {"timestamp": self.start + 1, "type": "token_usage_record",
             "payload": {"model": "gpt-6.2-sol", "usage": usage, "thread_token_usage": {"total_tokens": 100}}},
            {"timestamp": self.start + 11, "type": "event_msg",
             "payload": {"type": "token_count", "info": {"last_token_usage": usage, "total_token_usage": {"total_tokens": 1_100}}}},
            {"timestamp": self.start + 20, "type": "token_usage_record",
             "payload": {"model": "gpt-6.2-sol", "usage": usage, "thread_token_usage": {"total_tokens": 2_200}}},
            {"timestamp": self.start + 21, "type": "event_msg",
             "payload": {"type": "token_count", "info": {"last_token_usage": usage, "total_token_usage": {"total_tokens": 3_200}}}},
        ])
        data = CodexAdapter([self.root]).collect(self.start, self.end)
        self.assertEqual(len(data.turns), 2)
        self.assertEqual(sum(turn.cache_read_tokens for turn in data.turns), 3_000)

    def test_claude_blocking_error_receipt_and_prompt_tools_and_truncated_receipts(self):
        summary = {
            "timestamp": self.start + 5, "type": "system", "subtype": "stop_hook_summary",
            "sessionId": "session", "toolUseID": "stop-1", "hookCount": 3,
            "hookInfos": [{"command": "stop-cmd-1", "durationMs": 20},
                          {"command": "stop-cmd-2", "durationMs": 10},
                          {"command": "stop-cmd-3", "durationMs": 15}],
            "hookErrors": ["blocked"], "failedHookErrorIndexes": [], "preventedContinuation": True,
        }
        blocking = {
            "timestamp": self.start + 4, "type": "attachment", "sessionId": "session",
            "attachment": {"type": "hook_blocking_error", "hookEvent": "Stop", "toolUseID": "stop-1",
                           "blockingError": {"command": "stop-cmd-2", "blockingError": "stop blocked"}, "durationMs": 10},
        }
        self.write("claude_edge.jsonl", [
            blocking, summary,
            {"timestamp": self.start + 6, "type": "attachment", "sessionId": "session", "uuid": "p1",
             "attachment": {"type": "prompt_snapshot", "systemPrompt": ["sys"], "tools": [{"name": "A"}, {"name": "B"}, {"name": "C"}]}},
            {"timestamp": self.start + 7, "type": "attachment", "sessionId": "session", "uuid": "p2",
             "attachment": {"type": "prompt_snapshot", "systemPrompt": ["sys"], "leadingTools": ["Bash"]}},
            {"timestamp": self.start + 8, "type": "attachment", "sessionId": "session", "uuid": "p3",
             "attachment": {"type": "prompt_snapshot", "systemPrompt": ["sys"]}},
            {"timestamp": self.start + 10, "type": "user", "sessionId": "session", "message": {"content": [
                {"type": "tool_result", "is_error": True, "content": "The following parts require approval: rm"},
                {"type": "tool_result", "is_error": True, "content": "Command flagged, so this needs approval"},
                {"type": "tool_result", "is_error": True, "content": "A variable set in this command can't be checked"},
                {"type": "tool_result", "is_error": True, "content": "Redirect target in pipeline unanalyzable"},
                {"type": "tool_result", "content": "Error: result (206,835 characters across 3,631 lines) exceeds maximum allowed"},
            ]}},
        ])
        cdata = ClaudeCodeAdapter([self.root]).collect(self.start, self.end)
        crep = build_snapshot(cdata, "100s", self.start, self.end, ["claude-code"])
        self.assertEqual((crep["overall"]["stop_hook_runs"], crep["overall"]["hook_runs"], crep["overall"]["hook_denials"]),
                         (3, 3, 1))
        self.assertEqual((crep["overall"]["stop_hook_denials"], crep["overall"]["stop_hook_duration_ms_sum"]), (1, 45.0))
        self.assertEqual((crep["overall"]["friction_errors"], crep["overall"]["tool_errors"]), (4, 4))
        self.assertEqual(crep["cold_start_breakdown"]["claude-code"]["observed_startup"]["p50_prompt_tool_definitions"], 3)

        receipt = {"chunk_id": "chk", "exit_code": 1, "output": "grep miss", "wall_time_seconds": 0.01, "original_token_count": 3}
        self.write("codex_trunc.jsonl", [
            {"timestamp": self.start + 1, "type": "response_item",
             "payload": {"type": "function_call", "call_id": "e1", "name": "exec"}},
            {"timestamp": self.start + 2, "type": "response_item", "payload": {
                "type": "function_call_output", "call_id": "e1", "output": [
                    {"type": "input_text", "text": "Script completed\nWall time 0.01 seconds\nOutput:"},
                    {"type": "input_text", "text": f"Warning: truncated output (original token count: 99)\nTotal output lines: 2\n\n[{json.dumps(receipt)}]"},
                    {"type": "input_text", "text": f"[]\n{json.dumps({'status': 'fulfilled', 'value': {**receipt, 'exit_code': 2}})}"},
                ],
            }},
        ])
        xrep = build_snapshot(CodexAdapter([self.root]).collect(self.start, self.end), "100s", self.start, self.end, ["codex"])
        self.assertEqual(xrep["error_attribution"]["inner_nonzero_process_exits"], 2)
        self.assertEqual(xrep["overall"]["tool_errors"], 0)


class RemotePathTests(unittest.TestCase):
    UNC = ("\\\\server\\share\\repo", "//server/share/repo", "\\\\?\\C:\\repo", "\\\\.\\pipe\\x",
           "\\\\?\\UNC\\server\\share")

    def test_unc_and_device_paths_never_reach_filesystem_io(self):
        from unittest.mock import patch
        from harness_doctor import inventory
        from harness_doctor.adapters.base import remote_path
        from harness_doctor.models import Session

        adapter = CodexAdapter([], salt="16-character-minimum")
        for value in self.UNC:
            with self.subTest(value=value):
                self.assertTrue(remote_path(value))
                session = Session("sess", "")
                adapter.set_project(session, value)
                self.assertIsNone(session.project_path)
                self.assertTrue(session.project_hash.startswith("proj_"))
        self.assertFalse(remote_path("/home/user/repo"))
        self.assertFalse(remote_path("C:\\Users\\repo"))

        opened = []
        real_json = inventory._json

        def record(path, fallback=None):
            opened.append(str(path))
            return real_json(path, fallback)

        with tempfile.TemporaryDirectory() as temp, patch.object(inventory, "_json", record):
            local = Path(temp)
            projects = {Path(value) for value in self.UNC} | {local}
            servers = inventory._claude_servers(({}, {}), projects, set())
            self.assertEqual(servers, set())
            registry = {"plugins": {"remote@market": [{"installPath": value} for value in self.UNC]}}
            (local / "installed_plugins.json").write_text(json.dumps(registry), encoding="utf-8")
            files, plugin_servers, known = inventory._claude_plugins(local, {"enabledPlugins": {"remote@market": True}})
            self.assertEqual((files, plugin_servers, known), ([], set(), True))
        self.assertTrue(opened)
        for path in opened:
            self.assertFalse(remote_path(path), path)
            self.assertNotIn("server", path)
            self.assertNotIn("pipe", path)
