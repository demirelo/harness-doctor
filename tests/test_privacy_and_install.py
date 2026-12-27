"""Verify the installed surface, private state, and serialized output."""

import ast
import concurrent.futures
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from unittest.mock import patch

from harness_doctor.cli import main as cli_main
from harness_doctor.findings import Finding, Lever, Verify
from harness_doctor.privacy import HTML_REPORT_MARKER, mcp_server_label, model_label, run_salt, state_dir, tool_label
from harness_doctor.report_html import render_doctor_html


REPO = Path(__file__).resolve().parents[1]
LAUNCHER = REPO / "scripts" / "harness-doctor"
VERSION = (REPO / "VERSION").read_text(encoding="utf-8").strip()
STATE = "HARNESS_DOCTOR_HOME"
ENV_SALTS = ("HARNESS_DOCTOR_SALT", "HARNESS_TELEMETRY_SALT")


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def write_log(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")


def _flat(parts):
    return " ".join(part.strip() for part in parts if part and part.strip())


class _DrawerParser(HTMLParser):
    """Map each details element to its summary text, body text, and open state."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.drawers = []
        self.outside = []
        self._stack = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "details":
            self.drawers.append({
                "open": "open" in attrs,
                "class": attrs.get("class", ""),
                "summary": [],
                "body": [],
            })
            self._stack.append(("details", len(self.drawers) - 1))
        elif tag == "summary":
            self._stack.append(("summary", self._owner()))
        else:
            self._stack.append((tag, None))

    def handle_endtag(self, tag):
        for pos in range(len(self._stack) - 1, -1, -1):
            if self._stack[pos][0] == tag:
                del self._stack[pos:]
                return

    def handle_data(self, data):
        self._bucket().append(data)

    def _owner(self):
        for kind, index in reversed(self._stack):
            if kind == "details":
                return index
        return None

    def _bucket(self):
        summary_index = None
        details_index = None
        for kind, index in reversed(self._stack):
            if kind == "summary" and summary_index is None and index is not None:
                summary_index = index
            elif kind == "details" and details_index is None:
                details_index = index
                break
        if summary_index is not None:
            return self.drawers[summary_index]["summary"]
        if details_index is not None:
            return self.drawers[details_index]["body"]
        return self.outside


def parse_drawers(html_text):
    parser = _DrawerParser()
    parser.feed(html_text)
    parser.close()
    return parser


def assert_closed_drawer(test, parsed, title, body_marker, drawer_class, unique=True):
    matches = [drawer for drawer in parsed.drawers if title in _flat(drawer["summary"])]
    summaries = [_flat(drawer["summary"]) for drawer in parsed.drawers]
    test.assertEqual(len(matches), 1, summaries)
    drawer = matches[0]
    summary = _flat(drawer["summary"])
    body = _flat(drawer["body"])
    test.assertFalse(drawer["open"])
    test.assertEqual(drawer["class"], drawer_class)
    test.assertIn(title, summary)
    test.assertIn(body_marker, body)
    test.assertNotIn(body_marker, summary)
    if unique:
        outside = _flat(parsed.outside)
        other_bodies = " ".join(
            _flat(item["body"]) for item in parsed.drawers if item is not drawer
        )
        test.assertNotIn(body_marker, outside)
        test.assertNotIn(body_marker, other_bodies)
    return drawer


class PrivacyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="harness doctor tests ")
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        self.home = self.temp / "home PRIVATE_HOME_CANARY"
        self.home.mkdir()
        self.state = self.temp / "private state"
        self.claude = self.temp / "override PRIVATE_CLAUDE_PATH"
        self.codex = self.temp / "override PRIVATE_CODEX_PATH"
        self.gemini = self.home / ".gemini"
        self.env = {key: val for key, val in os.environ.items() if key not in (*ENV_SALTS, "PYTHONPATH")}
        self.env.update({
            "HOME": str(self.home), "USERPROFILE": str(self.home), STATE: str(self.state),
            "CLAUDE_CONFIG_DIR": str(self.claude), "CODEX_HOME": str(self.codex),
        })
        self.timestamp = time.time() - 120

    def run_cli(self, *args, launcher=LAUNCHER, env=None):
        return subprocess.run([sys.executable, str(launcher), *args], cwd=self.home, env=env or self.env,
                              capture_output=True, text=True, encoding="utf-8", check=False)

    def canary_inputs(self):
        canaries = {"PRIVATE_HOME_CANARY", "PRIVATE_CLAUDE_PATH", "PRIVATE_CODEX_PATH", "acme-internal-gpt",
                    "gpt-client-private-canary", "claude-internal-foo", "gemini-acme-ft"}

        def token(name):
            canary = f"CANARY_{name}_4287"
            self.assertNotIn(canary, canaries)
            canaries.add(canary)
            return canary

        def entry(offset, kind, **fields):
            return {"type": kind, "timestamp": self.timestamp + offset, **fields}

        cid = token("CLAUDE_TOOL_ID")
        csession = token("CLAUDE_SESSION_ID")
        model = "acme-internal-gpt"
        write_log(self.claude / "projects" / token("CLAUDE_PROJECT") / f"{token('CLAUDE_FILENAME')}.jsonl", [
            entry(0, "assistant", sessionId=csession, cwd=f"/Users/{token('CLAUDE_USER')}/repo", message={
                "id": token("CLAUDE_MESSAGE_ID"), "model": model, "usage": {"input_tokens": 2000},
                "content": [{"type": "text", "text": token("CLAUDE_ASSISTANT")},
                            {"type": "tool_use", "id": cid, "name": "mcp__" + token("CLAUDE_TOOL"),
                             "input": {"command": token("CLAUDE_COMMAND")}}],
            }),
            entry(1, "user", sessionId=csession, message={"content": [
                {"type": "text", "text": token("CLAUDE_PROMPT")},
                {"type": "tool_result", "tool_use_id": cid, "is_error": True,
                 "content": "InputValidationError: " + token("CLAUDE_OUTPUT")},
            ]}),
            entry(2, "attachment", attachment={
                "type": "hook_blocking_error", "hookEvent": token("CLAUDE_HOOK_EVENT"),
                "hookName": "PreToolUse:Edit:mcp__" + token("CLAUDE_HOOK_NAME"), "stderr": token("CLAUDE_HOOK_OUTPUT"),
            }),
            entry(3, "system", subtype="api_error", message=token("CLAUDE_API_ERROR")),
        ])
        did = token("CODEX_CALL_ID")
        write_log(self.codex / "sessions" / f"{token('CODEX_FILENAME')}.jsonl", [
            entry(0, "session_meta", payload={
                "id": token("CODEX_THREAD"), "session_id": token("CODEX_PARENT"), "cwd": token("CODEX_CWD"),
                "model": "gpt-client-private-canary", "title": token("CODEX_TITLE"),
            }),
            entry(1, "response_item", payload={
                "type": "function_call", "call_id": did, "name": token("CODEX_TOOL"), "arguments": token("CODEX_COMMAND"),
            }),
            entry(2, "response_item", payload={
                "type": "function_call_output", "call_id": did, "output": "Script failed: " + token("CODEX_OUTPUT"),
            }),
            entry(3, "response_item", payload={"type": "message", "content": token("CODEX_ASSISTANT")}),
            entry(4, "event_msg", payload={"type": "user_message", "message": token("CODEX_PROMPT")}),
            entry(5, "token_usage_record", payload={
                "response_id": token("CODEX_RESPONSE_ID"), "usage": {"input_tokens": 3000},
                "model": "claude-internal-foo",
            }),
        ])
        write_log(self.gemini / token("ANTIGRAVITY_SESSION") / "transcript.jsonl", [
            entry(0, "USER_INPUT", content=token("ANTIGRAVITY_PROMPT")),
            entry(1, "PLANNER_RESPONSE", model="gemini-acme-ft",
                  input_tokens=4000, thinking=token("ANTIGRAVITY_REASONING"), content=token("ANTIGRAVITY_ASSISTANT"),
                  tool_calls=[{"name": "mcp_" + token("ANTIGRAVITY_TOOL"),
                               "args": {"command": token("ANTIGRAVITY_COMMAND")}}]),
            entry(2, "ERROR_MESSAGE", error="HTTP 503 " + token("ANTIGRAVITY_OUTPUT")),
        ])
        for root, name in ((self.claude, "CLAUDE"), (self.gemini, "GEMINI")):
            write_json(root / "settings.json", {
                "mcpServers": {token(f"{name}_MCP_NAME"): {"env": {"VARIABLE": token(f"{name}_MCP_SECRET")}}},
                "hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": token(f"{name}_HOOK_COMMAND")}]}]},
            })
        for root, file, name in ((self.codex, "AGENTS.md", "CODEX"), (self.claude, "CLAUDE.md", "CLAUDE"),
                                 (self.gemini, "GEMINI.md", "GEMINI")):
            (root / file).write_text(token(f"{name}_RULE_CONTENT"), encoding="utf-8")
            skill = root / "skills" / token(f"{name}_SKILL_NAME") / "SKILL.md"
            skill.parent.mkdir(parents=True)
            skill.write_text(f"---\ndescription: {token(f'{name}_SKILL_DESCRIPTION')}\n---\n"
                             + token(f"{name}_SKILL_CONTENT"), encoding="utf-8")
        (self.codex / "config.toml").write_text(
            f'[mcp_servers."{token("CODEX_MCP_NAME")}"]\n'
            f'env = {{ TOKEN = "{token("CODEX_MCP_SECRET")}" }}\n', encoding="utf-8",
        )
        write_json(self.codex / "hooks.json", {
            "hooks": {"Stop": [{"hooks": [{"type": "command", "command": token("CODEX_HOOK_COMMAND")}]}]},
        })
        return canaries

    def test_all_outputs_exclude_canaries_and_inventory_keeps_only_counts(self):
        canaries = self.canary_inputs()
        output = []
        salt = "fixture-private-SALT-value"
        self.env["HARNESS_DOCTOR_SALT"] = salt
        canaries.add(salt)
        for args in ((), ("doctor", "--errors"), ("doctor", "--json"), ("doctor", "--save"),
                     ("doctor", "--save"), ("sessions", "--json"), ("sessions", "--sort", "context_share"),
                     ("doctor", "--json", "--full")):
            result = self.run_cli(*args)
            self.assertEqual((result.returncode, result.stderr), (0, ""))
            output.append(result.stdout + result.stderr)
        snapshots = sorted((self.state / "snapshots").glob("*.json"))
        self.assertEqual(len(snapshots), 2)
        for path in snapshots:
            output.append(path.read_text(encoding="utf-8"))
        for fmt in ((), ("--json",)):
            result = self.run_cli("delta", *(str(path) for path in snapshots), *fmt)
            self.assertEqual((result.returncode, result.stderr), (0, ""))
            output.append(result.stdout + result.stderr)
            at = datetime.fromtimestamp(self.timestamp, timezone.utc).date().isoformat()
            result = self.run_cli("delta", "--at", at, *fmt)
            self.assertEqual((result.returncode, result.stderr), (0, ""))
            output.append(result.stdout + result.stderr)
        result = self.run_cli("sessions", "--providers", "gpt-client-private-canary", "--json")
        self.assertEqual(result.returncode, 2)
        output.append(result.stdout + result.stderr)
        result = self.run_cli("doctor", "--errors", "--json")
        self.assertEqual(result.returncode, 0)
        self.assertLess(len(result.stdout.encode("utf-8")), 8000)
        self.assertIn("by_category", json.loads(result.stdout)["error_attribution"])
        output.append(result.stdout + result.stderr)
        doctor_html = self.temp / "canary-doctor.html"
        delta_html = self.temp / "canary-delta.html"
        at = datetime.fromtimestamp(self.timestamp, timezone.utc).date().isoformat()
        for html_args, target in ((("doctor", "--errors", "--html", str(doctor_html)), doctor_html),
                                  (("delta", "--at", at, "--html", str(delta_html)), delta_html)):
            res = self.run_cli(*html_args)
            self.assertEqual((res.returncode, res.stderr), (0, ""))
            content = target.read_text(encoding="utf-8")
            self.assertNotIn("<script", content.lower())
            self.assertNotIn("http://", content.lower())
            self.assertNotIn("https://", content.lower())
            output.append(res.stdout + res.stderr)
            output.append(content)
        combined = "\n".join(output)
        for canary in canaries:
            self.assertNotIn(canary, combined)
        report = json.loads(output[7])
        self.assertEqual(set(report["error_attribution"]), {
            "by_category", "by_tool", "by_bucket", "friction_by_category", "top_error_sessions", "top_block_reasons",
            "inner_nonzero_process_exits", "inner_nonzero_by_wrapper", "wrappers_with_nonzero_process_exits",
        })
        self.assertEqual(report["cold_start_inventory"]["scope"], "user + plugins")
        for counts in report["cold_start_inventory"]["by_provider"].values():
            self.assertEqual([counts[key]["count"] for key in ("mcp", "skills", "hooks", "rules")], [1, 1, 1, 1])
            self.assertEqual(counts["rules"]["lines"], 1)
        self.assertTrue(any(re.fullmatch(r"model_[a-z0-9]{8}", model)
                            for row in report["sessions"] for model in row["models"]))

    def test_ephemeral_salt_cannot_be_reversed_with_empty_salt_dictionary(self):
        with patch.dict(os.environ, self.env, clear=True):
            first, second = run_salt(), run_salt()
        aliases = ("acme-internal-gpt", "deploy-blue", "finance-cluster")
        dictionary = {model_label(alias, "") for alias in aliases}
        self.assertNotIn(model_label(aliases[0], first), dictionary)
        self.assertNotEqual(model_label(aliases[0], first), model_label(aliases[0], second))
        self.assertFalse(self.state.exists())
        self.assertEqual(model_label("gpt-5-mini", first), "gpt-5-mini")
        self.assertTrue(model_label("gpt-5/production", first).startswith("model_"))
        self.assertTrue(model_label("gpt-5\n", first).startswith("model_"))
        self.assertTrue(tool_label("private/Read", first).startswith("tool_"))

    def test_plain_launcher_is_zero_write_even_in_fresh_copy(self):
        copy = self.temp / "clean checkout"
        (copy / "scripts").mkdir(parents=True)
        shutil.copy2(LAUNCHER, copy / "scripts" / "harness-doctor")
        shutil.copy2(REPO / "VERSION", copy / "VERSION")
        shutil.copytree(REPO / "harness_doctor", copy / "harness_doctor",
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        write_log(self.codex / "sessions" / "thread.jsonl", [{
            "type": "token_usage_record", "timestamp": self.timestamp,
            "payload": {"usage": {"input_tokens": 150}},
        }])
        before = sorted(p.relative_to(self.temp) for p in self.temp.rglob("*"))
        run = self.run_cli(launcher=copy / "scripts" / "harness-doctor")
        self.assertEqual((run.returncode, run.stderr), (0, ""))
        self.assertEqual(before, sorted(p.relative_to(self.temp) for p in self.temp.rglob("*")))

    def test_two_parallel_saves_share_salt_and_use_unique_private_snapshots(self):
        self.canary_inputs()
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as workers:
            calls = [workers.submit(self.run_cli, "doctor", "--save", "--json") for _ in range(2)]
            results = [call.result() for call in calls]
        for result in results:
            self.assertEqual((result.returncode, result.stderr), (0, ""))
        snapshots = list((self.state / "snapshots").glob("*.json"))
        self.assertEqual(len(snapshots), 2)
        self.assertTrue(all(re.fullmatch(r"doctor-24h-\d{8}-\d{6}-[a-f0-9]{6}\.json", path.name)
                            for path in snapshots))
        salt = self.state / "salt"
        self.assertRegex(salt.read_text(encoding="ascii").strip(), r"^[a-f0-9]{32}$")
        reports = [json.loads(path.read_text(encoding="utf-8")) for path in snapshots]
        self.assertEqual([row["session_hash"] for row in reports[0]["sessions"]],
                         [row["session_hash"] for row in reports[1]["sessions"]])
        for result, snapshot in zip(results, snapshots):
            self.assertEqual(json.loads(result.stdout)["schema"], "harness-doctor.diagnosis/1")
            self.assertNotIn(salt.read_text(encoding="ascii"), result.stdout + snapshot.read_text(encoding="utf-8"))
        if os.name == "posix":
            for path in (*snapshots, salt):
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            for path in (self.state, salt.parent / "snapshots"):
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700)

    def test_state_precedence_and_explicit_salt_does_not_create_salt_file(self):
        explicit = self.temp / "custom output.json"
        result = self.run_cli("doctor", "--providers", "codex", "--save", str(explicit),
                              env={**self.env, "HARNESS_TELEMETRY_SALT": "legacy-valid-long-salt",
                                   "HARNESS_DOCTOR_SALT": "preferred-valid-salt"})
        self.assertEqual((result.returncode, result.stderr), (3, ""))
        self.assertTrue(explicit.is_file())
        self.assertFalse(self.state.exists())
        with patch.dict(os.environ, {**self.env, "XDG_STATE_HOME": str(self.temp / "xdg")}, clear=True):
            self.assertEqual(state_dir(), self.state)
            del os.environ[STATE]
            self.assertEqual(state_dir(), self.temp / "xdg" / "harness-doctor")
            del os.environ["XDG_STATE_HOME"]
            self.assertEqual(state_dir(), self.home / ".local" / "state" / "harness-doctor")

    @unittest.skipUnless(os.name == "posix" and shutil.which("sh"), "POSIX installer")
    def test_installer_allows_only_runtime_and_accepts_spaces(self):
        for dir_name in (".claude", ".codex", ".gemini"):
            (self.home / dir_name).mkdir()
        checkout = self.temp / "checkout with spaces"
        shutil.copytree(REPO, checkout, ignore=shutil.ignore_patterns(
            ".git", ".local", "__pycache__", "*.profraw", ".venv",
        ))
        locations = (
            self.home / ".agents/skills/harness-doctor", self.claude / "skills/harness-doctor",
            self.codex / "skills/harness-doctor",
            self.home / ".gemini/config/skills/harness-doctor",
        )
        for relative in ("harness_doctor", "harness_doctor/adapters"):
            cache = checkout / relative / "__pycache__"
            cache.mkdir()
            (cache / "fixture.pyc").write_bytes(str(checkout).encode("utf-8"))

        def install(*options):
            return subprocess.run(["sh", str(checkout / "scripts/install-skill.sh"), *options],
                                  cwd=self.home, env=self.env, capture_output=True, text=True, check=False)

        locations[0].parent.mkdir(parents=True)
        locations[0].symlink_to(checkout, target_is_directory=True)  # Migrate the old whole-checkout link.
        result = install()
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertIn('.local/bin:$PATH', result.stdout)
        self.assertFalse(locations[-1].exists())
        (self.home / ".gemini/antigravity").mkdir()
        for _ in range(2):
            result = install()
            self.assertEqual((result.returncode, result.stderr), (0, ""))
            for location in locations:
                self.assertFalse(location.is_symlink())
                self.assertEqual({item.name for item in location.iterdir()},
                                 {"SKILL.md", "harness_doctor", "scripts", "primitives", "VERSION", "LICENSE",
                                  ".harness-doctor-managed"})
                for directory, dirs, files in os.walk(location, followlinks=True):
                    self.assertNotIn("maintainer", dirs + files)
                    self.assertNotIn("__pycache__", dirs + files)
                    self.assertFalse(any(name.endswith(".pyc") for name in dirs + files))
                    if Path(directory).name in ("harness_doctor", "adapters"):
                        self.assertFalse(Path(directory).is_symlink())
                        self.assertTrue(all(name.endswith(".py") and (Path(directory) / name).is_symlink()
                                            for name in files))
                self.assertTrue((location / "scripts/harness-doctor").is_symlink())
                self.assertTrue((location / "primitives/README.md").is_symlink())
            self.assertFalse((self.home / ".codex/skills/harness-doctor").exists())
            self.assertFalse((self.home / ".claude/skills/harness-doctor").exists())
        binary = self.home / ".local/bin/harness-doctor"
        result = self.run_cli("--version", launcher=binary)
        self.assertEqual((result.returncode, result.stdout.strip()), (0, f"harness-doctor {VERSION}"))
        self.assertEqual(self.run_cli("--version", launcher=locations[0] / "scripts/harness-doctor").returncode, 0)
        self.canary_inputs()
        self.assertEqual(self.run_cli(launcher=binary).returncode, 0)
        result = subprocess.run([str(binary), "--version"], cwd=self.home, env=self.env,
                                capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0)
        (locations[-1] / ".harness-doctor-managed").unlink()
        untouched = locations[-1] / "owned.txt"
        untouched.write_text("keep", encoding="utf-8")
        self.assertEqual(install().returncode, 1)
        self.assertTrue(untouched.is_file())
        self.assertEqual(install("--force").returncode, 0)
        self.assertFalse(untouched.exists())
        binary.unlink()
        binary.write_text("my command", encoding="utf-8")
        self.assertEqual(install().returncode, 1)
        self.assertEqual(binary.read_text(encoding="utf-8"), "my command")
        self.assertEqual(install("--force").returncode, 0)
        self.assertTrue(binary.is_symlink())

    @unittest.skipUnless(os.name == "posix" and shutil.which("sh"), "POSIX installer")
    def test_installer_force_refuses_to_replace_its_own_checkout(self):
        checkout = self.home / ".agents/skills/harness-doctor"
        shutil.copytree(REPO, checkout, ignore=shutil.ignore_patterns(
            ".git", ".local", "__pycache__", "*.profraw", ".venv",
        ))
        before = sorted(str(path.relative_to(checkout)) for path in checkout.rglob("*"))
        for options in ((), ("--force",), ("--force", "--dry-run")):
            with self.subTest(options=options):
                result = subprocess.run(["sh", str(checkout / "scripts/install-skill.sh"), *options],
                                        cwd=self.home, env=self.env, capture_output=True, text=True, check=False)
                self.assertEqual(result.returncode, 1)
                self.assertIn("overlaps the checkout", result.stderr)
                self.assertEqual(sorted(str(path.relative_to(checkout)) for path in checkout.rglob("*")), before)
                self.assertTrue((checkout / "scripts/install-skill.sh").is_file())
        nested = self.home / "outer"
        inner = nested / "clone"
        shutil.copytree(REPO, inner, ignore=shutil.ignore_patterns(
            ".git", ".local", "__pycache__", "*.profraw", ".venv",
        ))
        link = self.home / ".agents/skills/harness-doctor"
        shutil.rmtree(link)
        link.symlink_to(nested, target_is_directory=True)
        result = subprocess.run(["sh", str(inner / "scripts/install-skill.sh"), "--force"],
                                cwd=self.home, env=self.env, capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((inner / "scripts/install-skill.sh").is_file())

    def test_strict_models_builtin_tools_and_salted_mcp_server_group(self):
        salt = "16-character-minimum"
        for value in ("gpt-client-private-canary", "claude-internal-foo", "gemini-acme-ft", "acme-internal-gpt",
                      "arn:aws:gpt-6", "/path/claude-opus-5", "gpt-6.2-astra-ft", "o3-manager", "gemini-3-wip",
                      "gpt-5-998877665544", "gpt-5.123", "gpt-5.1.1", "claude-opus-5-123",
                      "claude-opus-5-5-5", "claude-opus-5-19990101", "claude-opus-5-20261101-20261201",
                      "gemini-500-pro", "codex-5-500", "gpt-" + "8" * 500):
            with self.subTest(value=value):
                self.assertRegex(model_label(value, salt), r"^model_[a-f0-9]{8}$")
        for value in ("Claude-Opus-5-5", "claude-sonnet-5.5-20261201", "claude-haiku-5-5", "claude-fable-5",
                      "claude-mythos-5-2",
                      "GPT-6.2-Astra", "gpt-6.2-sol", "gpt-6-luna", "gpt-5-Codex-mini", "gemini-4-neon-high",
                      "o1-preview", "O2-PRO", "o3-mini-high", "o4-medium", "codex-latest", "codex-mini", "codex-6-2"):
            self.assertEqual(model_label(value, salt), value.lower())
        for tool in """ArtifactData js ToolSearch Monitor wait_agent spawn_agent AskUserQuestion ExitPlanMode
            TaskStop CronCreate CronDelete CronList EnterPlanMode EnterWorktree ExitWorktree ListMcpResourcesTool
            ReadMcpResourceTool NotebookRead TodoRead WebSearch WebFetch SendMessage Agent Task Skill LS Glob Grep
            Read Edit Write MultiEdit Bash exec shell exec_command apply_patch wait update_plan run_command read_file
            write_file edit_file search_web list_resources read_resource ask_question update_steps invoke_subagent
            send_message manage_task schedule""".split():
            self.assertEqual(tool_label(tool, salt), tool)
        label = tool_label("mcp__private-server__secret_tool", salt)
        self.assertRegex(label, r"^mcp_srv_[a-f0-9]{6}$")
        self.assertEqual(label, tool_label("mcp_private-server_other_tool", salt))
        self.assertEqual(label, tool_label("mcp__private_server__other_tool", salt))
        self.assertNotEqual(label, tool_label("mcp__private-server__secret_tool", "different-salt-value"))

    def test_blank_and_short_salts_and_interrupted_publication(self):
        env = {**self.env, "HARNESS_DOCTOR_SALT": "", "HARNESS_TELEMETRY_SALT": " "}
        self.assertEqual(self.run_cli("--json", env=env).returncode, 3)
        self.assertFalse(self.state.exists())
        for variable in ENV_SALTS:
            result = self.run_cli("--json", env={**env, variable: "weak-canary"})
            self.assertEqual(result.returncode, 2)
            self.assertIn("at least 16 characters", result.stderr)
            self.assertNotIn("weak-canary", result.stdout + result.stderr)
        with patch.dict(os.environ, env, clear=True):
            with patch("harness_doctor.privacy.os.fsync", side_effect=OSError("interrupted")):
                with self.assertRaises(OSError):
                    run_salt(persist=True)
            self.assertEqual(list(self.state.iterdir()), [])
            orphan = self.state / ".salt-left-behind"
            orphan.touch()
            salt = run_salt(persist=True)
            self.assertEqual(len(salt), 32)
            self.assertEqual(run_salt(), salt)
            self.assertTrue(orphan.is_file())

    def test_anonymous_inventory_usage_and_unreadable_configuration(self):
        shared = self.home / ".agents/skills/shared-canary/SKILL.md"
        shared.parent.mkdir(parents=True)
        shared.write_text("---\nname: private-name\ndescription: >-\n  One part\n  and more\n---\n"
                          "description: body canary ignored", encoding="utf-8")
        private = self.claude / "skills/private-claude/SKILL.md"
        private.parent.mkdir(parents=True)
        private.write_text('---\ndescription: "One value only"\n---\n' + "X" * 100, encoding="utf-8")
        if os.name == "posix":
            duplicate = self.codex / "skills/shared-canary"
            duplicate.parent.mkdir(parents=True)
            duplicate.symlink_to(shared.parent, target_is_directory=True)
        else:
            self.codex.mkdir()
        (self.codex / "config.toml").mkdir()
        write_json(self.claude / "settings.json", {"mcpServers": {"used-server": {}, "unused-server": {}}})
        write_log(self.claude / "projects/any.jsonl", [{
            "type": "assistant", "timestamp": self.timestamp, "message": {
                "usage": {"input_tokens": 100}, "content": [
                    {"type": "tool_use", "name": "mcp__used-server__private_action"},
                    {"type": "tool_use", "name": "Skill", "input": {"skill": "private-claude"}},
                ],
            },
        }])
        result = self.run_cli("doctor", "--json")
        inventory = json.loads(result.stdout)["inventory"]
        self.assertEqual(inventory["shared_skills"]["count"], 1)
        self.assertEqual(inventory["shared_skills"]["description_tokens_estimate"], len("One part and more") // 4)
        self.assertEqual(inventory["shared_skills"]["usage"], {"status": "unknown", "count": None})
        self.assertEqual(inventory["scope"], "user + plugins")
        claude = inventory["by_provider"]["claude-code"]
        self.assertEqual((claude["skills"]["count"], claude["skills"]["description_tokens_estimate"]), (1, 3))
        self.assertEqual(claude["skills"]["usage"], {"status": "short_window", "count": None})
        long_window = json.loads(self.run_cli("doctor", "--json", "--window", "7d").stdout)
        self.assertEqual(long_window["inventory"]["by_provider"]["claude-code"]["skills"]["usage"],
                         {"status": "no_calls_observed", "count": 0})
        self.assertEqual(claude["mcp"]["usage"], {"status": "no_calls_observed", "count": 1})
        codex = inventory["by_provider"]["codex"]
        self.assertEqual((codex["mcp"]["status"], codex["mcp"]["count"]), ("unknown", None))
        self.assertEqual(codex["skills"]["count"], 0)
        self.assertEqual(codex["skills"]["usage"], {"status": "unknown", "count": None})
        for name in ("private-claude", "shared-canary", "used-server", "One part", "One value"):
            self.assertNotIn(name, result.stdout + result.stderr)
        with (self.claude / "projects/any.jsonl").open("a", encoding="utf-8") as stream:
            stream.write("broken line\n")
        report = json.loads(self.run_cli("doctor", "--json", "--providers", "claude-code").stdout)
        self.assertEqual(report["coverage"]["claude-code"]["status"], "partial_coverage")
        for item in ("mcp", "skills"):
            self.assertEqual(report["inventory"]["by_provider"]["claude-code"][item]["usage"],
                             {"status": "unknown", "count": None})

    def test_codex_attributes_namespaces_and_code_mode_without_exposing_inputs(self):
        salt = "fixture-codex-mcp-usage"
        self.env["HARNESS_DOCTOR_SALT"] = salt
        private_names = (
            "namespace-private", "legacy-private", "exec-private", "js-private", "runtime-private", "unused-private",
        )
        self.codex.mkdir()
        (self.codex / "config.toml").write_text("".join(f"[mcp_servers.{name}]\n" for name in private_names),
                                                encoding="utf-8")
        write_log(self.codex / "sessions/test.jsonl", [
            {"type": "token_usage_record", "timestamp": self.timestamp,
             "payload": {"usage": {"input_tokens": 3000}}},
        ])
        calls = [
            {"name": "private_operation", "namespace": "mcp__namespace_private"},
            {"name": "private_operation", "namespace": "mcp_legacy_private"},
            {"name": "exec", "arguments": json.dumps({"code": "await tools.mcp__exec_private__private_operation()"})},
            {"name": "js", "namespace": "mcp__runtime_private",
             "input": "await tools.mcp__js_private__private_operation()"},
        ]
        path = self.codex / "sessions/test.jsonl"
        with path.open("a", encoding="utf-8") as stream:
            for index, payload in enumerate(calls):
                for kind, fields in (
                    ("function_call", payload), ("function_call_output", {"output": "Error: private-canary"}),
                ):
                    stream.write(json.dumps({"type": "response_item", "timestamp": self.timestamp + index,
                                             "payload": {"type": kind, "call_id": str(index), **fields}}) + "\n")
        args = ("doctor", "--providers", "codex", "--json")
        result = self.run_cli(*args, "--full")
        report = json.loads(result.stdout)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(report["cold_start_inventory"]["by_provider"]["codex"]["mcp"]["usage"],
                         {"status": "no_calls_observed", "count": 1})
        for name in private_names[:2]:
            self.assertEqual(report["error_attribution"]["by_tool"][mcp_server_label(name, salt)], 1)
        for value in (*private_names, *(name.replace("-", "_") for name in private_names),
                      "private_operation", "private-canary"):
            self.assertNotIn(value, result.stdout + result.stderr)
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"type": "response_item", "timestamp": self.timestamp + 10,
                                     "payload": {"type": "custom_tool_call", "name": "js",
                                                 "input": "await tools[dynamicName]()"}}) + "\n")
        mcp = json.loads(self.run_cli(*args).stdout)["inventory"]["by_provider"]["codex"]["mcp"]
        self.assertEqual(mcp, {"count": 6, "status": "known", "usage": {"status": "unknown", "count": None},
                               "observed_in_window": {"count": 5, "status": "known"}})

    def test_antigravity_prefers_dedicated_configuration_and_falls_back_for_empty_file(self):
        def hooks(event, count):
            return {event: [{"type": "command", "command": "private_canary"}] * count}

        write_json(self.gemini / "settings.json", {"hooks": hooks("PreToolUse", 1),
                                                   "mcpServers": {"fallback-private": {}}})
        write_json(self.gemini / "config/hooks.json", {"hook-group": hooks("PreInvocation", 2)})
        mcp_config = self.gemini / "antigravity/mcp_config.json"
        write_json(mcp_config, {"mcpServers": {"private-1": {}, "private-2": {}}})
        for expected in (2, 1):
            result = self.run_cli("doctor", "--providers", "antigravity", "--json")
            report = json.loads(result.stdout)
            inventory = report["inventory"]["by_provider"]["antigravity"]
            self.assertEqual((inventory["hooks"]["count"], inventory["mcp"]["count"]), (2, expected))
            self.assertNotIn("fallback-private", result.stdout)
            self.assertNotIn("private_canary", result.stdout)
            mcp_config.write_text("", encoding="utf-8")

    def test_private_numeric_model_aliases_in_every_json_output(self):
        models = ("gpt-5-998877665544", "gpt-5." + "6" * 500)
        for index, model in enumerate(models):
            write_log(self.codex / f"sessions/private-{index}.jsonl", [
                {"type": "token_usage_record", "timestamp": self.timestamp,
                 "payload": {"usage": {"input_tokens": 250_000}, "model": model,
                             "model_context_window": 290_000}},
            ])
        path = self.temp / "snapshot.json"
        args = ("doctor", "--providers", "codex", "--json")
        compact = self.run_cli(*args, "--save", str(path))
        full = self.run_cli(*args, "--full")
        sessions = self.run_cli("sessions", "--providers", "codex", "--json")
        for result in (compact, full, sessions):
            self.assertEqual(result.returncode, 0)
        saved = path.read_text(encoding="utf-8")
        for text in (compact.stdout, full.stdout, saved, sessions.stdout):
            for model in models:
                self.assertNotIn(model, text)
        for report in (json.loads(full.stdout), json.loads(saved), json.loads(sessions.stdout)):
            self.assertEqual(len(report["sessions"]), 2)
            for row in report["sessions"]:
                self.assertRegex(row["models"][0], r"^model_[a-f0-9]{8}$")
        threads = json.loads(compact.stdout)["top_threads"]
        self.assertEqual(len(threads), 2)
        for row in threads:
            self.assertRegex(row["model"], r"^model_[a-f0-9]{8}$")

    def test_streamed_snapshot_matches_json_and_cleans_up_on_encoding_failure(self):
        from harness_doctor.privacy import write_snapshot

        target = self.temp / "report.json"
        report = {"sessions": [{"count": 3, "label": "☃"}]}
        write_snapshot(report, target, "test")
        expected = json.dumps(report, indent=2, allow_nan=False) + "\n"
        self.assertEqual(target.read_text(encoding="utf-8"), expected)
        report["sessions"].append({"count": float("nan")})
        with self.assertRaises(ValueError):
            write_snapshot(report, target, "test")
        self.assertEqual(target.read_text(encoding="utf-8"), expected)
        fresh = self.temp / "new.json"
        with self.assertRaises(ValueError):
            write_snapshot(report, fresh, "test")
        self.assertFalse(fresh.exists())
        self.assertEqual(list(self.temp.glob(".snapshot-*")), [])

    def test_save_refuses_non_snapshots_and_can_replace_a_valid_snapshot(self):
        path = self.temp / "private-save-canary.json"
        args = ("doctor", "--json", "--save", str(path))
        for invalid in ("private content", "{}", '{"schema_version":"0.3"}',
                        '{"schema_version":"0.3","privacy":{"mode":"strict"}}'):
            path.write_text(invalid, encoding="utf-8")
            result = self.run_cli(*args)
            self.assertEqual(result.returncode, 2)
            self.assertIn("Choose a new --save path", json.loads(result.stdout)["error"])
            self.assertNotIn("private-save-canary", result.stdout + result.stderr)
            self.assertEqual(path.read_text(encoding="utf-8"), invalid)
        path.unlink()
        self.assertEqual(self.run_cli(*args).returncode, 3)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["privacy"]["mode"], "strict")
        self.assertEqual(self.run_cli(*args).returncode, 3)
        if os.name == "posix":
            link = self.temp / "symlink.json"
            before = path.read_bytes()
            link.symlink_to(path)
            result = self.run_cli("doctor", "--json", "--save", str(link))
            self.assertEqual(result.returncode, 2)
            self.assertTrue(link.is_symlink())
            self.assertEqual(path.read_bytes(), before)

    def test_compact_budget_top_thread_shape_and_saved_full_snapshot(self):
        error = "Error: permission denied " + "private-long-error " * 500
        for index in range(101):
            tool = {"type": "function_call", "call_id": index + 1, "name": f"mcp__private-{index}__test"}
            usage = {"type": "token_usage_record", "timestamp": self.timestamp,
                     "payload": {"usage": {"input_tokens": 500_000, "cached_input_tokens": 490_000},
                                 "model": "gpt-6." + "6" * 500}}
            write_log(self.codex / f"sessions/private-thread-{index}.jsonl", [
                usage, {"type": "response_item", "timestamp": self.timestamp + 1, "payload": tool},
                {"type": "response_item", "timestamp": self.timestamp + 2,
                 "payload": {"type": "function_call_output", "call_id": index + 1, "output": error}},
            ])
            write_log(self.claude / f"projects/private-thread-{index}.jsonl", [{
                "type": "assistant", "timestamp": self.timestamp, "message": {
                    "model": "claude-opus-5-5", "usage": {"cache_read_input_tokens": 950_000},
                },
            }])
            write_log(self.gemini / f"private-thread-{index}/transcript.jsonl", [{
                "type": "PLANNER_RESPONSE", "timestamp": self.timestamp, "model": "gemini-4-neon",
                "input_tokens": 950_000,
            }])
        target = self.temp / "private-scan.json"
        for args in (("--json",), ("doctor", "--json", "--save", str(target))):
            result = self.run_cli(*args)
            self.assertEqual((result.returncode, result.stderr), (0, ""))
            self.assertTrue(result.stdout.endswith("\n"))
            self.assertLess(len(result.stdout.encode("utf-8")), 8000)
            compact = json.loads(result.stdout)
            self.assertEqual(compact["schema"], "harness-doctor.diagnosis/1")
            self.assertEqual(compact["headline"]["sessions"], 303)
            self.assertEqual(compact["health"], "attention")
            self.assertEqual(len(compact["findings"]), 3)
            self.assertEqual(len(compact["top_threads"]), 3)
            for row in compact["top_threads"]:
                self.assertEqual(set(row), {"provider", "utc_date", "session_hash", "model", "kind", "turns",
                                            "size_mb", "metric_name", "metric_value", "top_category"})
            self.assertNotIn("private-long-error", result.stdout)
        content = target.read_text(encoding="utf-8")
        report = json.loads(content)
        self.assertEqual(report["schema_version"], "0.3")
        self.assertEqual(report["metric_definitions_version"], "4")
        self.assertEqual(len(report["sessions"]), 303)
        self.assertGreater(len(content.encode("utf-8")), 8000)
        self.assertEqual(self.run_cli("delta", str(target), str(target), "--json").returncode, 0)
        self.assertEqual(self.run_cli("--window", "4d").returncode, 0)
        self.assertEqual(self.run_cli("-V").stdout.strip(), f"harness-doctor {VERSION}")
        expanded = self.run_cli("doctor", "--errors", "--json")
        self.assertEqual(expanded.returncode, 0)
        self.assertLess(len(expanded.stdout.encode("utf-8")), 8000)
        errors = json.loads(expanded.stdout)["error_attribution"]
        self.assertEqual(sum(errors["by_tool"].values()) + errors["other_tool_errors"], 101)
        self.assertGreater(errors["other_tool_errors"], 0)

    def test_doctor_triage_text_and_agent_finding_use_same_threshold(self):
        write_log(self.claude / "projects/private-thread.jsonl", [{
            "type": "assistant", "timestamp": self.timestamp, "sessionId": "private-thread",
            "message": {"model": "claude-opus-5-5", "usage": {"input_tokens": 53_492}},
        }])
        args = ("doctor", "--providers", "claude-code", "--set", "cold_start=45000:target")
        terminal = self.run_cli(*args)
        report = json.loads(self.run_cli(*args, "--json").stdout)
        lines = terminal.stdout.splitlines()
        self.assertEqual(terminal.returncode, 0)
        self.assertTrue(lines[0].startswith(f"HARNESS DOCTOR {VERSION}"))
        self.assertIn("MainCold", lines[1])
        self.assertIn("ColdP50", lines[1])
        self.assertIn("53,492 vs 45,000 tokens", terminal.stdout)
        finding, = report["findings"]
        self.assertIn(finding["evidence_note"], terminal.stdout)
        self.assertNotIn("deletion_safety_check", finding)
        verify = finding["verify"]
        self.assertEqual(verify["command"], "harness-doctor doctor --window 1h --providers claude-code")
        self.assertIsNone(verify["earliest_date"])
        self.assertIn(verify["command"], terminal.stdout)
        self.assertTrue(finding["levers"][0]["reversible"])
        self.assertNotIn("Roots ", terminal.stdout)

    def test_terminal_tables_align_and_label_error_categories(self):
        write_log(self.codex / "sessions/test.jsonl", [
            {"timestamp": self.timestamp, "type": "token_usage_record",
             "payload": {"model": "gpt-5", "usage": {"input_tokens": 154_983}}},
            {"timestamp": self.timestamp, "type": "token_usage_record",
             "payload": {"model": "gpt-5", "usage": {"input_tokens": 154_984}}},
            {"timestamp": self.timestamp, "type": "response_item",
             "payload": {"type": "function_call", "name": "Read", "call_id": "abc"}},
            {"timestamp": self.timestamp + 1, "type": "response_item",
             "payload": {"type": "function_call_output", "call_id": "abc",
                         "output": "Error: no such file or directory"}},
        ])
        doctor = self.run_cli("doctor", "--providers", "codex")
        row = next(line for line in doctor.stdout.splitlines() if line.startswith("codex "))
        self.assertEqual(row.split(), ["codex", "1", "1", "0.00%", "100.00%", "154,984", "1", "154,983", "0"])
        sessions = self.run_cli("sessions", "--providers", "codex")
        self.assertIn("Window source  Top category", sessions.stdout)
        self.assertRegex(sessions.stdout, r"default +file_not_found")
        path = self.temp / "test-snapshot.json"
        self.assertEqual(self.run_cli("doctor", "--save", str(path), "--providers", "codex").returncode, 0)
        delta = self.run_cli("delta", str(path), str(path))
        marks = {line.index("->") for line in delta.stdout.splitlines() if "->" in line}
        self.assertEqual(len(marks), 1)

    def test_html_report_is_offline_private_and_refuses_unrelated_targets(self):
        canaries = self.canary_inputs()
        doctor_html = self.temp / "reports" / "doctor-report.html"
        res = self.run_cli("doctor", "--html", str(doctor_html))
        self.assertEqual((res.returncode, res.stderr), (0, ""))
        self.assertIn("Saved private HTML report.", res.stdout)
        self.assertFalse(self.state.exists())
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(doctor_html.stat().st_mode), 0o600)
        html_text = doctor_html.read_text(encoding="utf-8")
        self.assertTrue(html_text.startswith(f"<!DOCTYPE html>\n{HTML_REPORT_MARKER}"))
        self.assertIn("<svg", html_text)
        doctor_drawers = parse_drawers(html_text)
        self.assertTrue(all(not drawer["open"] for drawer in doctor_drawers.drawers))
        assert_closed_drawer(
            self, doctor_drawers, "Main-thread cold starts", "Median tokens", "section-details",
        )
        assert_closed_drawer(self, doctor_drawers, "Top threads", "Trigger", "section-details")
        assert_closed_drawer(
            self, doctor_drawers, "Cold-start inventory", "MCP configured", "section-details",
        )
        self.assertNotIn("<script", html_text.lower())
        self.assertNotIn("http://", html_text.lower())
        self.assertNotIn("https://", html_text.lower())
        for canary in canaries:
            self.assertNotIn(canary, html_text + res.stdout + res.stderr)

        # Updating an existing Harness Doctor HTML report and combining --html with --json works cleanly.
        json_res = self.run_cli("doctor", "--errors", "--html", str(doctor_html), "--json")
        self.assertEqual((json_res.returncode, json_res.stderr), (0, ""))
        self.assertLess(len(json_res.stdout.encode("utf-8")), 8000)
        errors_html = doctor_html.read_text(encoding="utf-8")
        error_drawers = parse_drawers(errors_html)
        assert_closed_drawer(
            self, error_drawers, "Error & friction attribution",
            "Tool errors by category", "section-details",
        )
        assert_closed_drawer(self, error_drawers, "Top threads", "Trigger", "section-details")
        self.assertNotIn("Saved private HTML report.", json_res.stdout)

        full = self.run_cli("doctor", "--errors", "--json", "--full")
        self.assertEqual((full.returncode, full.stderr), (0, ""))
        report = json.loads(full.stdout)
        finding = Finding(
            id="fixture-friction",
            severity="high",
            provider="claude-code",
            title="Fixture friction headline",
            observed=1.0,
            threshold=0.05,
            unit="rate",
            denominator=1,
            culprits=[{"category": "invalid_tool_args", "share_pct": 100}],
            levers=[Lever(
                "Review the blocked tool call",
                True,
                "$CLAUDE_CONFIG_DIR/settings.json",
                ["Open the hook denial for this window."],
            )],
            deletion_safety_check="Keep the hook until the bad call is gone.",
            verify=Verify("friction_rate", "harness-doctor doctor --window 24h", "2026-12-03"),
            evidence_note="Fixture evidence stays inside the drawer.",
        )
        finding_html = render_doctor_html(
            report, [finding], report["top_threads"], expanded=True,
        )
        finding_drawers = parse_drawers(finding_html)
        finding_drawer = assert_closed_drawer(
            self, finding_drawers, "Measured details",
            "Fixture evidence stays inside the drawer.", "details-inline",
        )
        finding_summary = _flat(finding_drawer["summary"])
        finding_outside = _flat(finding_drawers.outside)
        self.assertIn("2 details", finding_summary)
        self.assertNotIn("metric", finding_summary.lower())
        self.assertIn("harness-doctor doctor --window 24h", _flat(finding_drawer["body"]))
        for visible in ("Fixture friction headline", "Next step", "Review the blocked tool call"):
            self.assertIn(visible, finding_outside)
            self.assertNotIn(visible, _flat(finding_drawer["body"]))
        for canary in canaries:
            self.assertNotIn(canary, finding_html)

        delta_html = self.temp / "reports" / "delta-report.html"
        at = datetime.fromtimestamp(self.timestamp, timezone.utc).date().isoformat()
        delta_res = self.run_cli("delta", "--at", at, "--metric", "friction_rate", "--html", str(delta_html))
        self.assertEqual((delta_res.returncode, delta_res.stderr), (0, ""))
        self.assertIn("Saved private HTML report.", delta_res.stdout)
        delta_text = delta_html.read_text(encoding="utf-8")
        self.assertTrue(delta_text.startswith(f"<!DOCTYPE html>\n{HTML_REPORT_MARKER}"))
        delta_drawers = parse_drawers(delta_text)
        self.assertTrue(delta_drawers.drawers)
        self.assertTrue(all(not drawer["open"] for drawer in delta_drawers.drawers))
        self.assertIn("Overall", _flat(delta_drawers.outside))
        self.assertNotIn(
            "Overall", " ".join(_flat(drawer["summary"]) for drawer in delta_drawers.drawers),
        )
        self.assertIn("friction_rate", _flat(delta_drawers.outside))
        for provider in ("claude-code", "codex", "antigravity"):
            provider_drawer = assert_closed_drawer(
                self, delta_drawers, provider, "friction_rate", "section-details", unique=False,
            )
            self.assertNotIn("Overall", _flat(provider_drawer["summary"]))
        self.assertNotIn("<script", delta_text.lower())
        self.assertNotIn("http://", delta_text.lower())
        self.assertNotIn("https://", delta_text.lower())

        unrelated = self.temp / "secret-unrelated-CANARY.html"
        unrelated.write_text("<html><body>keep existing</body></html>", encoding="utf-8")
        for bad_target in (str(unrelated), str(self.temp), ""):
            refused = self.run_cli("doctor", "--html", bad_target)
            self.assertEqual(refused.returncode, 2)
            self.assertNotIn("secret-unrelated-CANARY", refused.stderr)
        self.assertEqual(unrelated.read_text(encoding="utf-8"), "<html><body>keep existing</body></html>")

        if os.name == "posix":
            symlink = self.temp / "report-link.html"
            symlink.symlink_to(doctor_html)
            refused_link = self.run_cli("doctor", "--html", str(symlink))
            self.assertEqual(refused_link.returncode, 2)
            self.assertTrue(symlink.is_symlink())

    def test_tty_colors_respect_no_color_and_pipe(self):
        write_log(self.codex / "sessions/test.jsonl", [
            {"timestamp": self.timestamp, "type": "token_usage_record",
             "payload": {"model": "gpt-5", "usage": {"input_tokens": 52_000}}},
        ])

        class FakeTty(io.StringIO):
            def __init__(self, encoding="utf-8"):
                super().__init__()
                self._encoding = encoding

            @property
            def encoding(self):
                return self._encoding

            def isatty(self):
                return True

        clean_env = {k: v for k, v in self.env.items() if k != "NO_COLOR"}
        clean_env["TERM"] = "xterm-256color"
        snap = self.temp / "tty-snap.json"
        with patch.dict(os.environ, clean_env, clear=True):
            buf = FakeTty()
            with patch("sys.stdout", buf):
                self.assertEqual(cli_main(["doctor", "--providers", "codex", "--save", str(snap)]), 0)
            tty_out = buf.getvalue()
            self.assertIn("\033[", tty_out)
            self.assertIn("─", tty_out)

            delta_buf = FakeTty()
            with patch("sys.stdout", delta_buf):
                self.assertEqual(cli_main(["delta", str(snap), str(snap)]), 0)
            delta_lines = delta_buf.getvalue().splitlines()
            marks = {line.index("->") for line in delta_lines if "->" in line}
            self.assertEqual(len(marks), 1)

            cp1252_buf = FakeTty(encoding="cp1252")
            with patch("sys.stdout", cp1252_buf):
                self.assertEqual(cli_main(["doctor", "--providers", "codex"]), 0)
            self.assertNotIn("─", cp1252_buf.getvalue())

        for var, val in (("NO_COLOR", "1"), ("TERM", "dumb")):
            buf = FakeTty()
            with patch.dict(os.environ, {**clean_env, var: val}, clear=True), patch("sys.stdout", buf):
                self.assertEqual(cli_main(["doctor", "--providers", "codex"]), 0)
            self.assertNotIn("\033[", buf.getvalue())

        piped = io.StringIO()
        with patch.dict(os.environ, clean_env, clear=True), patch("sys.stdout", piped):
            self.assertEqual(cli_main(["doctor", "--providers", "codex"]), 0)
        self.assertNotIn("\033[", piped.getvalue())

    def test_local_labels_keep_exports_redacted_and_include_plugin_and_observed_inventory(self):
        project = self.home / "project-label-fixture"
        project.mkdir()
        write_json(project / ".mcp.json", {"mcpServers": {"project-config-server": {"env": {"KEY": "config-secret-canary"}}}})
        self.claude = self.home / "claude-local"
        self.env["CLAUDE_CONFIG_DIR"] = str(self.claude)
        root = self.claude / "plugins" / "test-plugin"
        write_json(root / ".mcp.json", {"plugin-config-server": {"command": "plugin-command-canary"}})
        for skill in (root / "skills/plugin-label-fixture/SKILL.md", self.claude / "skills/user-label-fixture/SKILL.md"):
            skill.parent.mkdir(parents=True)
            skill.write_text("---\ndescription: " + "x" * 136 + "\n---\nbody-secret-canary\n", encoding="utf-8")

        transcript = self.claude / "projects/transcript-label-fixture.jsonl"
        write_log(transcript, [{
            "type": "assistant", "timestamp": self.timestamp, "cwd": str(project),
            "message": {"usage": {"input_tokens": 50_000}, "content": [
                {"type": "text", "text": "reply-secret-canary"},
                {"type": "tool_use", "name": "mcp__observed-label-fixture__search", "id": "mcp",
                 "input": {"token": "call-secret-canary"}},
                {"type": "tool_use", "name": "Bash", "id": "bash", "input": {"command": "call-secret-canary"}},
            ]},
        }, {
            "type": "user", "timestamp": self.timestamp + 1, "message": {"content": [
                {"type": "text", "text": "prompt-secret-canary"},
                {"type": "tool_result", "tool_use_id": "bash", "is_error": True,
                 "content": "<tool_use_error>\nA variable in this command can't be checked\nerror-secret-canary"},
            ]},
        }])
        snap, html, profile = [self.temp / name for name in ("export.json", "export.html", "thresholds.json")]
        args = ("doctor", "--providers", "claude-code", "--errors")
        reveal = self.run_cli(*args, "--reveal", "--save", str(snap), "--html", str(html),
                              "--calibrate", "--thresholds", str(profile), "--json")
        self.assertEqual((reveal.returncode, reveal.stderr), (0, ""))
        visible = json.loads(reveal.stdout)
        labels = ("project-label-fixture", "transcript-label-fixture", "observed-label-fixture",
                  "plugin-label-fixture", "user-label-fixture", "project-config-server", "plugin-config-server")
        strict_runs = [self.run_cli(*args), self.run_cli(*args, "--json"), self.run_cli(*args, "--redact")]
        for run in strict_runs:
            self.assertEqual((run.returncode, run.stderr), (0, ""))
        exports = "\n".join(path.read_text(encoding="utf-8") for path in (snap, html, profile))
        strict_output = exports + "\n".join(run.stdout for run in strict_runs)
        for label in labels:
            self.assertIn(label, reveal.stdout)
            self.assertNotIn(label, strict_output)
        self.assertTrue(visible["local_sessions"][0]["transcript_path"].startswith("~/"))
        self.assertEqual(visible["local_sessions"][0]["project_label"], "project-label-fixture")
        inv = visible["inventory"]["by_provider"]["claude-code"]
        self.assertEqual(inv["mcp"]["count"], 2)
        self.assertEqual(inv["mcp"]["observed_in_window"]["count"], 1)
        self.assertEqual(inv["plugin_skills"]["avg_description_tokens_estimate"], 34)
        self.assertEqual(inv["skills"]["usage"]["status"], "short_window")
        self.assertEqual(visible["error_attribution"]["top_block_reasons"], {"bash_var_uncheckable": 1})
        self.assertIn("bash_var_uncheckable", html.read_text(encoding="utf-8"))
        self.assertNotIn("secret-canary", reveal.stdout + strict_output)
        self.assertNotIn("plugin-command-canary", reveal.stdout + strict_output)
        self.assertEqual(json.loads(snap.read_text(encoding="utf-8"))["privacy"]["mode"], "strict")
        sessions = ("sessions", "--providers", "claude-code")
        self.assertIn("project-label-fixture", self.run_cli(*sessions, "--json", "--reveal").stdout)
        self.assertNotIn("project-label-fixture", self.run_cli(*sessions, "--json").stdout)
        for command in ("doctor", "sessions"):
            for flags in (("--redact", "--reveal"), ("--reveal-local",)):
                self.assertEqual(self.run_cli(command, *flags).returncode, 2)

        class Tty(io.StringIO):
            def isatty(self):
                return True

        with patch.dict(os.environ, self.env, clear=True):
            for flags, revealed in (((), True), (("--redact",), False), (("--json",), False)):
                tty = Tty()
                with patch("sys.stdout", tty):
                    self.assertEqual(cli_main([*sessions, *flags]), 0)
                self.assertEqual("transcript-label-fixture" in tty.getvalue(), revealed)

    def test_startup_metadata_and_process_receipts_are_private_in_all_reports(self):
        def attachment(kind, uuid, **fields):
            return {"type": "attachment", "timestamp": self.timestamp, "uuid": uuid,
                    "attachment": {"type": kind, **fields}}

        prompt = "private-system-prompt-canary"
        skills = "private-description-canary" * 100
        listing = attachment("skill_listing", "initial", isInitial=True, skillCount=291, content=skills,
                             names=["private-loaded-skill-canary"])
        write_log(self.claude / "projects/startup.jsonl", [
            listing, listing,
            attachment("skill_listing", "later", isInitial=False, skillCount=999, content=skills),
            attachment("prompt_snapshot", "prompt", systemPrompt=[prompt, "abcd"], tools=[
                {"name": "private-tool-schema-canary", "description": prompt},
            ]),
            {"type": "assistant", "timestamp": self.timestamp + 1,
             "message": {"usage": {"input_tokens": 55_000}, "id": "startup", "model": "claude-opus-5"}},
        ])
        write_log(self.codex / "sessions/receipt.jsonl", [
            {"type": "response_item", "timestamp": self.timestamp,
             "payload": {"type": "function_call", "call_id": "run", "name": "exec"}},
            {"type": "response_item", "timestamp": self.timestamp + 1, "payload": {
                "type": "function_call_output", "call_id": "run", "output": [
                    {"type": "input_text", "text": "Script completed\nWall time 0.01 seconds\nOutput:"},
                    {"type": "input_text", "text": json.dumps(
                        {"chunk_id": "private-chunk-canary", "exit_code": 1, "wall_time_seconds": 0.01,
                         "original_token_count": 5, "output": "private-command-output-canary"})},
                ],
            }},
        ])
        snap, html, profile = [self.temp / name for name in ("startup.json", "startup.html", "startup-profile.json")]
        args = ("doctor", "--providers", "claude-code,codex", "--errors")
        exported = self.run_cli(*args, "--json", "--html", str(html), "--save", str(snap), "--calibrate",
                                "--thresholds", str(profile))
        plain = self.run_cli(*args, "--redact")
        local = self.run_cli(*args, "--json", "--reveal")
        for result in (exported, plain, local):
            self.assertEqual((result.returncode, result.stderr), (0, ""))
        compact = json.loads(exported.stdout)
        self.assertLess(len(exported.stdout.encode("utf-8")), 8000)
        exported.stdout.encode("cp1252")
        observed = compact["inventory"]["by_provider"]["claude-code"]["observed_startup"]
        self.assertEqual(observed["initial_skill_samples"], 1)
        self.assertEqual(observed["p50_initial_skill_count"], 291)
        self.assertEqual(observed["p50_initial_skill_tokens_estimate"], len(skills) // 4)
        self.assertEqual(observed["p50_system_prompt_chars"], len(prompt) + 4)
        self.assertEqual(observed["p50_prompt_tool_definitions"], 1)
        self.assertEqual(compact["error_attribution"]["inner_nonzero_by_wrapper"], {"exec": 1})
        self.assertEqual(compact["error_attribution"]["codex_tool_errors"], 0)
        report = json.loads(snap.read_text(encoding="utf-8"))
        self.assertEqual(report["cold_start_breakdown"]["claude-code"]["observed_startup"], observed)
        html_text = html.read_text(encoding="utf-8")
        for result in (plain.stdout, html_text):
            self.assertIn("Initial skill listings", result)
            self.assertIn("Inner nonzero process exits 1 · Affected wrappers 1", result)
        for value in (exported.stdout, local.stdout, plain.stdout, html_text, json.dumps(report),
                      profile.read_text(encoding="utf-8")):
            self.assertNotIn("-canary", value)

    def test_revealed_inventory_names_are_capped_in_text_output(self):
        for idx in range(10):
            skill = self.claude / f"skills/revealed-skill-{idx:02d}/SKILL.md"
            skill.parent.mkdir(parents=True, exist_ok=True)
            skill.write_text("---\ndescription: short skill\n---\n", encoding="utf-8")
        write_log(self.claude / "projects/thread.jsonl", [{
            "type": "assistant", "timestamp": self.timestamp,
            "message": {"usage": {"input_tokens": 5_000}, "content": [{"type": "text", "text": "ok"}]},
        }])
        res = self.run_cli("doctor", "--providers", "claude-code", "--reveal")
        self.assertEqual((res.returncode, res.stderr), (0, ""))
        self.assertIn(", +4 more", res.stdout)
        for idx in range(6):
            self.assertIn(f"revealed-skill-{idx:02d}", res.stdout)
        for idx in range(6, 10):
            self.assertNotIn(f"revealed-skill-{idx:02d}", res.stdout)

    def test_claude_plugins_respect_enabled_plugins_and_delta_prints_actual_days(self):
        enabled_root = self.claude / "plugins/cache/enabled-p/1.0"
        disabled_root = self.claude / "plugins/cache/disabled-p/1.0"
        for root, label in ((enabled_root, "enabled-skill"), (disabled_root, "disabled-skill")):
            skill = root / "skills" / label / "SKILL.md"
            skill.parent.mkdir(parents=True)
            skill.write_text("---\ndescription: short\n---\n", encoding="utf-8")
            write_json(root / ".mcp.json", {"mcpServers": {f"{label}-srv": {}}})
        write_json(self.claude / "plugins/installed_plugins.json", {
            "version": 2,
            "plugins": {
                "enabled-p@mkt": [{"installPath": str(enabled_root)}],
                "disabled-p@mkt": [{"installPath": str(disabled_root)}],
            },
        })
        write_json(self.claude / "settings.json", {"enabledPlugins": {"enabled-p@mkt": True, "disabled-p@mkt": False}})
        write_log(self.claude / "projects/plug.jsonl", [{
            "type": "assistant", "timestamp": self.timestamp,
            "message": {"usage": {"input_tokens": 5_000}, "content": [{"type": "text", "text": "ok"}]},
        }])
        res = self.run_cli("doctor", "--providers", "claude-code", "--reveal", "--json")
        self.assertEqual((res.returncode, res.stderr), (0, ""))
        inv = json.loads(res.stdout)["inventory"]["by_provider"]["claude-code"]
        self.assertEqual(inv["plugin_skills"]["count"], 1)
        self.assertEqual(inv["plugin_skills"]["names"], ["enabled-p:enabled-skill"])
        self.assertEqual(inv["mcp"]["count"], 1)
        self.assertNotIn("disabled-skill", res.stdout)

        at = datetime.fromtimestamp(self.timestamp, timezone.utc).date().isoformat()
        dres = self.run_cli("delta", "--at", at, "--days", "3", "--providers", "claude-code")
        self.assertEqual(dres.returncode, 0)
        self.assertIn("Exploratory shifts across 3-day windows", dres.stdout)
        self.assertNotIn("7-day windows", dres.stdout)

    def test_thresholds_privacy_refuses_unrelated_targets_and_canary_leak(self):
        canaries = self.canary_inputs()
        tpath = self.temp / "configs" / "thresholds.json"
        res = self.run_cli("doctor", "--calibrate", "--set", "codex.cold_start=20000:target",
                           "--thresholds", str(tpath))
        self.assertEqual((res.returncode, res.stderr), (0, ""))
        self.assertIn("Saved private thresholds.", res.stdout)
        self.assertFalse(self.state.exists())
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(tpath.stat().st_mode), 0o600)
        ttext = tpath.read_text(encoding="utf-8")
        for canary in canaries:
            self.assertNotIn(canary, ttext + res.stdout + res.stderr)

        unrelated = self.temp / "unrelated-CANARY-config.json"
        unrelated.write_text('{"keep": true}', encoding="utf-8")
        for bad_args in (
            ("doctor", "--calibrate", "--thresholds", str(unrelated)),
            ("doctor", "--calibrate", "--thresholds", str(self.temp)),
            ("doctor", "--calibrate", "--thresholds", ""),
            ("doctor", "--thresholds", str(self.temp / "missing-CANARY.json")),
            ("doctor", "--set", "invalid-spec-CANARY"),
        ):
            bad = self.run_cli(*bad_args)
            self.assertEqual(bad.returncode, 2)
            self.assertNotIn("CANARY", bad.stdout + bad.stderr)
        self.assertEqual(unrelated.read_text(encoding="utf-8"), '{"keep": true}')

        if os.name == "posix":
            link = self.temp / "thresh-link.json"
            link.symlink_to(tpath)
            bad_link = self.run_cli("doctor", "--calibrate", "--thresholds", str(link))
            self.assertEqual(bad_link.returncode, 2)
            self.assertTrue(link.is_symlink())


class StaticPrivacyTests(unittest.TestCase):
    def test_launcher_parses_as_python_36(self):
        raw = LAUNCHER.read_text(encoding="utf-8")
        # Python 3.13+ can no longer set a feature version below 3.7.
        lowest = 6 if sys.version_info < (3, 13) else 7
        tree = ast.parse(raw, feature_version=(3, lowest))
        for node in ast.walk(tree):
            self.assertNotIsInstance(node, (ast.AnnAssign, ast.JoinedStr, ast.NamedExpr))
            self.assertFalse(isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr))
            self.assertFalse(isinstance(node, ast.ImportFrom) and node.module == "__future__")

    def test_runtime_ast_has_zero_network_and_zero_exec(self):
        allowed_stdlib = {
            "__future__", "argparse", "collections", "dataclasses", "datetime", "hashlib", "hmac", "html",
            "json", "math", "os", "pathlib", "re", "secrets", "stat", "sys", "tempfile", "time",
        }
        allowed_os = {
            "O_CREAT", "O_EXCL", "O_WRONLY", "environ", "fdopen", "fsync", "link", "open", "path", "replace", "walk",
        }
        dynamic_names = {"__builtins__", "__import__", "compile", "delattr", "eval", "exec", "getattr", "setattr", "vars"}
        dynamic_attributes = (dynamic_names - {"compile"}) | {"__dict__", "__getattribute__", "__subclasses__"}
        runtime_files = sorted((REPO / "harness_doctor").rglob("*.py"))
        runtime_modules = {".".join(path.relative_to(REPO).with_suffix("").parts).removesuffix(".__init__")
                           for path in runtime_files}
        for path in (*runtime_files, LAUNCHER):
            with self.subTest(path=path.name):
                nodes = list(ast.walk(ast.parse(path.read_text(encoding="utf-8"))))
                os_aliases = set()
                for node in nodes:
                    if isinstance(node, ast.Import):
                        for item in node.names:
                            self.assertIn(item.name, allowed_stdlib)
                            if item.name == "os":
                                os_aliases.add(item.asname or item.name)
                    elif isinstance(node, ast.ImportFrom):
                        self.assertTrue(all(item.name != "*" for item in node.names))
                        if node.level:
                            package = path.parent.relative_to(REPO).parts
                            self.assertLessEqual(node.level, len(package))
                            module = ".".join((*package[:len(package) - node.level + 1],
                                               *((node.module,) if node.module else ())))
                            self.assertIn(module, runtime_modules)
                        elif path == LAUNCHER and node.module == "harness_doctor.cli":
                            self.assertEqual([item.name for item in node.names], ["main"])
                        else:
                            self.assertIn(node.module, allowed_stdlib)
                            if node.module == "os":
                                self.assertTrue(all(item.name in allowed_os for item in node.names))
                for node in nodes:
                    if isinstance(node, ast.Name):
                        self.assertNotIn(node.id, dynamic_names)
                    elif isinstance(node, ast.Attribute):
                        self.assertNotIn(node.attr, dynamic_attributes)
                        if isinstance(node.value, ast.Name) and node.value.id in os_aliases:
                            self.assertIn(node.attr, allowed_os)
