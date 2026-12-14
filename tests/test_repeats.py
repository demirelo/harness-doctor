"""Check project scope, paired evidence, and privacy for the repeats command."""

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from harness_doctor.cli import main


END = 1767225600
COMMAND = "python3 -c 'print(\"PRIVATE_BODY\")'"


def claude_call(cid, command=COMMAND, start=END - 100, failed=False):
    return [
        {"type": "assistant", "timestamp": start, "message": {"content": [
            {"type": "tool_use", "name": "Bash", "input": {"command": command}, "id": cid}]}},
        {"type": "user", "timestamp": start + 1, "message": {"content": [
            {"type": "tool_result", "tool_use_id": cid, "content": "PRIVATE_RESULT", "is_error": failed}]}},
    ]


def codex_call(cid, command=COMMAND, name="exec_command", start=END - 50, output="PRIVATE_RESULT"):
    custom = name == "exec"
    kind = "custom_tool_call" if custom else "function_call"
    params = {"input": command} if custom else {"arguments": json.dumps({"cmd": command})}
    return [
        {"type": "response_item", "timestamp": start,
         "payload": {"type": kind, "call_id": cid, "name": name, **params}},
        {"type": "response_item", "timestamp": start + 1,
         "payload": {"type": kind + "_output", "call_id": cid, "output": output}},
    ]


class RepeatTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.project = str(self.root / "PRIVATE_PROJECT")
        self.claude = self.root / "projects"
        self.codex = self.root / "sessions"
        self.state = self.root / "state"
        self.env = patch.dict(os.environ, {
            "CLAUDE_CONFIG_DIR": str(self.root), "CODEX_HOME": str(self.root),
            "HARNESS_DOCTOR_HOME": str(self.state), "HARNESS_DOCTOR_SALT": "", "HARNESS_TELEMETRY_SALT": "",
        })
        self.env.start()
        self.addCleanup(self.env.stop)

    def write(self, root, thread, *pairs, project=None, subagent=False):
        root.mkdir(exist_ok=True)
        cwd = self.project if project is None else project
        rows = [entry for pair in pairs for entry in pair]
        if root == self.codex:
            rows.insert(0, {"type": "session_meta", "timestamp": END - 4000,
                            "payload": {"id": thread, "cwd": cwd, "is_root": not subagent}})
        else:
            rows[0].update(cwd=cwd, sessionId=thread)
        target = root / f"PRIVATE_FILE_{thread}.jsonl"
        target.write_text("\n" + "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        return target

    def invoke(self, *args, code=0, text=False):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            result = main(["repeats", "--until", "2026-01-01T00:00:00Z", *args, *([] if text else ["--json"])])
        self.assertEqual(result, code, err.getvalue())
        self.assertFalse(self.state.exists())
        for token in ["PRIVATE_BODY", "PRIVATE_RESULT", "PRIVATE_CALL", "PRIVATE_QUERY"]:
            self.assertNotIn(token, out.getvalue() + err.getvalue())
        if "--reveal" not in args:
            self.assertNotIn("PRIVATE_", out.getvalue() + err.getvalue())
        return out.getvalue() if text else json.loads(out.getvalue())

    def test_exact_inputs_cross_providers_with_private_evidence(self):
        self.write(self.claude, "a", claude_call("PRIVATE_CALL", failed=True), claude_call("c2", start=END - 90))
        self.write(self.codex, "b", codex_call("b1"), subagent=True)
        report = self.invoke()
        self.assertEqual(report["schema"], "harness-doctor.repeats/1")
        self.assertEqual(report["coverage_status"], "observed")
        row, = report["groups"]
        self.assertEqual((row["family"], row["calls"], row["sessions"]), ("inline Python", 3, 2))
        self.assertEqual((row["tool_errors"], row["subagent_sessions"], row["top_session_share_pct"]), (1, 1, 66.7))
        self.assertEqual(row["providers"], {"claude-code": 2, "codex": 1})
        self.assertNotIn("examples", row)
        self.assertIn("inline Python", self.invoke(text=True))
        row, = self.invoke("--reveal")["groups"]
        self.assertIn("PRIVATE_PROJECT", row["project"])
        self.assertEqual([(r["provider"], r["call_line"], r["result_line"]) for r in row["examples"]],
                         [("codex", 3, 4), ("claude-code", 4, 5)])
        self.assertIn("PRIVATE_FILE", self.invoke("--reveal", text=True))

    def test_only_matching_project_at_call_time_and_exact_search(self):
        changed = [{"type": "turn_context", "timestamp": END - 30, "payload": {"cwd": self.project + "-other"}}]
        self.write(self.codex, "a", codex_call("a"), changed, codex_call("b", start=END - 20))
        self.write(self.claude, "b", claude_call("c"), project=self.project + "-other")
        self.write(self.codex, "c", codex_call("d"), project="relative")
        report = self.invoke("--search", "PRIVATE_BODY")
        self.assertEqual((report["matched_calls"], report["skipped_unknown_project"]), (3, 1))
        self.assertEqual(report["groups"][0]["calls"], 2)
        scoped = self.invoke("--project", self.project)
        self.assertEqual((scoped["matched_calls"], scoped["groups"]), (1, []))
        self.assertEqual(self.invoke("--search", "PRIVATE_QUERY.*")["matched_calls"], 0)

    def test_ignore_invalid_project_changes_and_mcp_lookalikes(self):
        invalid = claude_call("invalid")
        invalid[0]["cwd"] = "//PRIVATE_NETWORK/dir"
        self.write(self.claude, "one", claude_call("before"), invalid)
        mcp = codex_call("mcp")
        mcp[0]["payload"]["namespace"] = "mcp__PRIVATE_SERVER"
        self.write(self.codex, "two", mcp)
        report = self.invoke()
        self.assertEqual((report["matched_calls"], report["skipped_unknown_project"]), (1, 1))
        self.assertEqual(report["groups"], [])

    def test_code_arguments_and_shell_arrays(self):
        for thread in ("one", "two"):
            js = codex_call(thread, name="js")
            js[0]["payload"]["arguments"] = json.dumps({"code": "text('PRIVATE_BODY')"})
            shell = codex_call(thread + "-cmd", ["sh", "-c", COMMAND], "shell")
            direct = codex_call(thread + "-direct", name="shell_command")
            direct[0]["payload"]["arguments"] = {"command": "git status"}
            self.write(self.codex, thread, js, shell, direct)
        rows = self.invoke()["groups"]
        self.assertEqual({row["family"] for row in rows}, {"JavaScript", "shell argv", "Git status"})

    def test_family_and_exact_inputs_are_separate(self):
        self.write(self.claude, "a", claude_call("a"), claude_call("b"))
        self.write(self.claude, "b", claude_call("c", "python3 - <<'PY'\nprint(1)\nPY"))
        self.assertEqual(self.invoke()["groups"], [])
        row, = self.invoke("--min-sessions", "1")["groups"]
        self.assertEqual((row["calls"], row["distinct_inputs"]), (2, 1))
        family, = self.invoke("--by", "family")["groups"]
        self.assertEqual((family["family"], family["distinct_inputs"]), ("inline Python", 2))
        self.assertNotIn("input_hash", family)

    def test_rank_by_sessions_then_calls_and_show_truncation(self):
        for i in range(3):
            pairs = [claude_call(f"{i}-git", "git status")]
            if i < 2:
                pairs.extend(claude_call(f"{i}-{j}") for j in range(4))
            self.write(self.claude, str(i), *pairs)
        report = self.invoke("--limit", "1")
        self.assertEqual(report["total_groups"], 2)
        row, = report["groups"]
        self.assertEqual(row["family"], "Git status")
        self.assertEqual(len(self.invoke("--min-sessions", "3")["groups"]), 1)

    def test_exclude_pending_orphan_copied_and_out_of_window_calls(self):
        good = codex_call("ok", start=END - 3600)
        self.write(self.codex, "one", good, good, codex_call("early", start=END - 3601),
                   codex_call("pending")[:1], codex_call("orphan")[1:], codex_call("late", start=END - 1))
        self.write(self.codex, "copy", good)
        report = self.invoke("--window", "1h")
        self.assertEqual((report["matched_calls"], report["skipped_duplicates"], report["groups"]), (1, 1, []))

    def test_code_mode_receipts_and_interleaved_results(self):
        receipt = {"chunk_id": "r", "wall_time_seconds": 1, "original_token_count": 3,
                   "exit_code": 1, "output": "PRIVATE_RESULT"}
        output = [{"type": "input_text", "text": "Script completed\nWall time 1 seconds\nOutput:\n"},
                  {"type": "input_text", "text": json.dumps([receipt, receipt])}]
        for thread in ("a", "b"):
            first = codex_call(thread, "await tools.exec_command(PRIVATE_BODY)", "exec", output=output)
            second = codex_call(thread + "2", "git diff", output="Process exited with code 1")
            self.write(self.codex, thread, [first[0], second[0], second[1], first[1]])
        report = self.invoke("--providers", "codex", "--reveal", "--search", "exec_command")
        row, = report["groups"]
        self.assertEqual((row["calls"], row["tool_errors"], row["inner_nonzero_exits"]), (2, 0, 4))
        self.assertEqual(row["examples"][0]["result_line"], 6)

    def test_fork_with_new_call_cannot_claim_its_parents_repeat(self):
        for parent, fork in (("a", "z"), ("z", "a")):
            with self.subTest(parent=parent):
                copied = codex_call("old", start=END - 90)
                self.write(self.codex, parent, copied)
                self.write(self.codex, fork, copied, codex_call("new", start=END - 20))
                report = self.invoke("--reveal")
                self.assertEqual(report["skipped_duplicates"], 1)
                row, = report["groups"]
                self.assertEqual((row["calls"], row["sessions"]), (2, 2))
                self.assertIn(f"_{parent}.jsonl", row["examples"][1]["transcript"])

    def test_missing_or_invalid_cwd_is_skipped_for_both_providers(self):
        for i, value in enumerate((None, "", 123, [], "omit")):
            for root, call in ((self.codex, codex_call), (self.claude, claude_call)):
                path = self.write(root, str(i), call(str(i)))
                records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]
                fields = records[0].get("payload", records[0])
                if value == "omit":
                    del fields["cwd"]
                else:
                    fields["cwd"] = value
                path.write_text("".join(json.dumps(rec) + "\n" for rec in records), encoding="utf-8")
        report = self.invoke()
        self.assertEqual((report["matched_calls"], report["skipped_unknown_project"]), (0, 10))

    def test_null_fields_delayed_timestamp_and_fallback_command(self):
        wrapped = codex_call("wrapper", "text(1)", "exec")
        wrapped[0]["payload"]["arguments"] = None
        direct = codex_call("direct")
        direct[0]["payload"]["arguments"] = {"cmd": None, "command": "git diff"}
        self.write(self.codex, "a", wrapped, direct)
        pair = claude_call("delayed", "git diff")
        pending = dict(pair[0], timestamp=None)
        self.write(self.claude, "b", [pending, *pair])
        report = self.invoke()
        self.assertEqual(report["matched_calls"], 3)
        self.assertEqual(report["groups"][0]["family"], "Git diff")

    def test_argv_search_matches_unicode_and_ignores_json_separators(self):
        for thread in ("one", "two"):
            self.write(self.codex, thread, codex_call(thread, ["sh", "-c", "echo café"], "shell"),
                       codex_call(thread + "-empty", ["  "], "shell"))
        self.assertEqual(self.invoke("--search", "café")["matched_calls"], 2)
        self.assertEqual(self.invoke("--search", '", "')["matched_calls"], 0)
        self.assertEqual(self.invoke()["matched_calls"], 2)

    def test_no_data_malformed_files_and_invalid_options(self):
        self.assertEqual(self.invoke(code=3)["coverage_status"], "no_sources")
        path = self.write(self.codex, "a", codex_call("a"))
        path.write_text("bad json\n" + path.read_text(encoding="utf-8"), encoding="utf-8")
        self.assertEqual(self.invoke()["coverage_status"], "partial_coverage")
        for option, value in (("--providers", "antigravity"), ("--search", ""), ("--project", "//PRIVATE_PROJECT"),
                              ("--min-sessions", "0"), ("--limit", "-1"), ("--by", "PRIVATE_QUERY")):
            self.assertIn("error", self.invoke(option, value, code=2))
