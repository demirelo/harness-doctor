"""Check denominators, UTC cutoffs, and delta verdicts."""

import contextlib
import io
import json
import os
import tempfile
import time
import unittest
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from harness_doctor import METRIC_DEFINITIONS_VERSION
from harness_doctor.cli import main
from harness_doctor.adapters.base import Window
from harness_doctor.adapters.codex import CodexAdapter
from harness_doctor.delta import compute_delta, load_snapshot
from harness_doctor.findings import Finding, Lever, Verify, compact_json, diagnose_snapshot, top_threads
from harness_doctor.report_html import render_doctor_html
from harness_doctor.suggestions import PATHS, suggest_cuts
from harness_doctor.inventory import cold_start_inventory
from harness_doctor.metrics import _context_default, build_snapshot
from harness_doctor.models import CollectedData, Coverage, HookMetric, Session, ToolMetric, TurnMetric
from harness_doctor.thresholds import COLD_P50, apply_overrides, calibrate_profile, evaluate_consumption, is_stale_profile, parse_override


DAY = 86_400
START = (1_780_000_000 // DAY) * DAY


def snapshot(start, *, days=6, count=25, context=100_000, provider="codex"):
    session = Session("sess_test", "proj_test", transcript_bytes=2500, first_seen_ts=start)
    for day in range(days):
        for n in range(count):
            timestamp = start + day * DAY + n
            session.turns.append(TurnMetric(timestamp, "gpt-test", context, 0, 0, 200))
            session.tools.append(ToolMetric(timestamp, "Read", 25.0, None))
    data = CollectedData({(provider, session.session_hash): session}, {provider: Coverage([], status="observed")})
    return build_snapshot(data, f"{days}d", start, start + days * DAY, [provider])


class DeltaTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        self.codex = self.home / "private" / "sessions"
        env = patch.dict(os.environ, {
            "CODEX_HOME": str(self.codex.parent), "HARNESS_DOCTOR_HOME": str(self.home / "state"),
            "HOME": str(self.home), "USERPROFILE": str(self.home),
        })
        env.start()
        self.addCleanup(env.stop)

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(list(args))
        return code, out.getvalue(), err.getvalue()

    def test_empty_window_no_sources_and_parse_failure(self):
        def check(status):
            code, output, err = self.cli("doctor", "--providers", "codex", "--json")
            self.assertEqual((code, err), (3, ""))
            report = json.loads(output)
            self.assertEqual(report["coverage_status"], status)
            self.assertEqual(report["coverage"]["codex"]["status"], status)
            self.assertEqual(report["findings"], [])
            self.assertTrue(report["recovery"])
            _, text, _ = self.cli("doctor", "--providers", "codex")
            self.assertIn(f"Coverage {status}\n{report['recovery']}\n", text)
            self.assertLess(text.index(report["recovery"]), text.index("Cold-start inventory"))
            self.assertNotIn("prun", text.lower())
            self.assertNotIn("healthy", text.lower())
            inventory = report["inventory"]["by_provider"]["codex"]
            self.assertEqual(inventory["mcp"]["usage"], {"status": "unknown", "count": None})
            self.assertEqual(inventory["skills"]["usage"], {"status": "unknown", "count": None})

        self.codex.parent.mkdir()
        (self.codex.parent / "config.toml").write_text("[mcp_servers.example]\n", encoding="utf-8")
        check("no_sources")
        self.codex.mkdir()
        path = self.codex / "test.jsonl"
        path.write_text(json.dumps({"timestamp": START, "type": "session_meta"}) + "\n", encoding="utf-8")
        check("empty_window")
        path.write_text("broken\n" + json.dumps({"timestamp": "invalid"}) + "\n", encoding="utf-8")
        check("parse_failure")

    def test_delta_noise_primary_and_planted_shift(self):
        before = snapshot(START)
        after = snapshot(START + 6 * DAY)
        equal = compute_delta(before, after, metric="avg_context_tokens")
        self.assertEqual(equal["summary"]["improved_count"], 0)
        self.assertEqual(equal["summary"]["regressed_count"], 0)
        self.assertEqual(equal["overall"][0]["verdict"], "within_noise")
        self.assertEqual(equal["overall"][0]["role"], "primary")
        self.assertEqual(equal["by_provider"]["codex"][1]["role"], "exploratory")
        shifted = compute_delta(before, snapshot(START + 6 * DAY, context=70_000), metric="avg_context_tokens")
        self.assertEqual(shifted["overall"][0]["verdict"], "improved")
        self.assertEqual(shifted["overall"][0]["diff"], -30_000)
        self.assertEqual(shifted["overall"][1]["verdict"], "moved")
        self.assertEqual(compute_delta(before, snapshot(START, context=70_000))["overall"][0]["verdict"], "moved")
        small = compute_delta(before, snapshot(START + 6 * DAY, context=91_000))
        self.assertEqual(small["overall"][0]["verdict"], "within_noise")
        other_provider = compute_delta(before, snapshot(START + 6 * DAY, provider="claude-code"))
        self.assertTrue(all(row["verdict"] == "not_comparable" for row in other_provider["overall"]))

    def test_delta_requires_observations_and_qualifying_baseline_days(self):
        before = snapshot(START)
        few = snapshot(START + 6 * DAY, count=3, context=30_000)
        self.assertEqual(compute_delta(before, few)["overall"][0]["verdict"], "insufficient_data")
        short = snapshot(START, days=4)
        movable = snapshot(START + 4 * DAY, days=4, context=30_000)
        self.assertEqual(compute_delta(short, movable)["overall"][0]["verdict"], "insufficient_data")

    def test_window_rates_and_percentiles_use_observations(self):
        session = Session("sess_test", "proj_test")
        session.turns.extend([TurnMetric(START, "gpt-test", 30, 0, 0, 0)] * 100)
        session.turns.append(TurnMetric(START + DAY, "gpt-test", 20_000, 0, 0, 0))
        session.tools.extend([ToolMetric(START, "Read", 1.0, None)] * 100)
        session.tools.append(ToolMetric(START + DAY, "Read", 300.0, "file_not_found"))
        session.tools.append(ToolMetric(START + DAY, "Read", 100.0, "permission_denied"))
        session.tools.append(ToolMetric(START + DAY, "Read", 100.0, "network_or_api_error"))
        data = CollectedData({("codex", "sess_test"): session}, {"codex": Coverage([], status="observed")})
        result = build_snapshot(data, "2d", START, START + 2 * DAY, ["codex"])
        self.assertAlmostEqual(result["overall"]["friction_rate"], 1 / 103)
        self.assertAlmostEqual(result["overall"]["agent_or_env_rate"], 1 / 103)
        self.assertAlmostEqual(result["overall"]["tool_error_rate"], 3 / 103)
        self.assertEqual(result["overall"]["work_external_errors"], 1)
        self.assertEqual(result["error_attribution"]["by_bucket"],
                         {"harness_friction": 1, "agent_or_env": 1, "work_or_external": 1})
        self.assertNotIn("completed_tools", result["overall"])
        self.assertEqual(result["overall"]["p95_context_tokens"], 30)
        self.assertEqual(result["daily"]["overall"][datetime.fromtimestamp(START + DAY, timezone.utc)
                                                    .date().isoformat()]["friction_errors"], 1)

    def test_at_partial_after_disk_and_exact_bounds(self):
        day = datetime(2026, 1, 2, tzinfo=timezone.utc)
        pivot = day.timestamp()
        self.codex.mkdir(parents=True)
        path = self.codex / "test.jsonl"
        path.write_text("".join(json.dumps({
            "timestamp": ts, "type": "token_usage_record",
            "payload": {"usage": {"input_tokens": 42}},
        }) + "\n" for ts in (pivot - 1, pivot, pivot + 50)), encoding="utf-8")
        with patch("harness_doctor.cli.time.time", return_value=pivot + 50):
            code, output, err = self.cli("delta", "--at", "2026-01-02",
                                         "--providers", "codex", "--json")
        self.assertEqual((code, err), (0, ""))
        report = json.loads(output)
        self.assertTrue(report["partial_after"])
        self.assertEqual(report["before_window"]["duration_hours"], 7 * 24)
        self.assertEqual(report["before_coverage"]["codex"]["files_skipped_stale"], 0)
        self.assertEqual(report["after_coverage"]["codex"]["files_scanned"], 1)
        self.assertEqual(report["before_window"]["until_utc"], datetime.fromtimestamp(pivot, timezone.utc).isoformat())
        self.assertEqual(report["before_window"]["until_utc"], report["after_window"]["since_utc"])
        self.assertEqual(report["overall"][0]["observations_before"], 1)
        self.assertEqual(report["overall"][0]["observations_after"], 1)
        self.assertTrue(all(row["reason"] == "historical_disk_unavailable" for row in report["overall"][-2:]))
        cache_per_tool = next(row for row in report["overall"] if row["metric"] == "cache_read_per_tool")
        self.assertEqual(cache_per_tool["reason"], "partial_after")

    def test_delta_ignores_partial_utc_dates_and_requires_three_after_days(self):
        before, after = snapshot(START), snapshot(START + 6 * DAY, context=60_000)
        before["window"]["since_utc"] = datetime.fromtimestamp(START + 1, timezone.utc).isoformat()
        after["window"]["since_utc"] = datetime.fromtimestamp(START + 6 * DAY + 1, timezone.utc).isoformat()
        after["window"]["until_utc"] = datetime.fromtimestamp(START + 12 * DAY - 1, timezone.utc).isoformat()
        row = compute_delta(before, after, metric="avg_context_tokens")["overall"][0]
        self.assertEqual((row["qualifying_baseline_days"], row["qualifying_after_days"], row["verdict"]),
                         (5, 4, "improved"))
        kept = list(after["daily"]["overall"])[1:3]
        after["daily"]["overall"] = {day: after["daily"]["overall"][day] for day in kept}
        row = compute_delta(before, after, metric="avg_context_tokens")["overall"][0]
        self.assertEqual((row["qualifying_after_days"], row["verdict"]), (2, "insufficient_data"))

    def test_delta_requires_a_strict_majority_crossing_the_pooled_edge(self):
        before, after = snapshot(START), snapshot(START + 6 * DAY, context=150_000)
        days = list(after["daily"]["overall"].values())
        for row, value in zip(days, (400_000, 400_000, 50_000, 50_000)):
            row["avg_context_tokens"] = value
        for row in days[4:]:
            row["context_count"] = 0
        result = compute_delta(before, after, metric="avg_context_tokens")["overall"][0]
        self.assertEqual((result["after_days_crossing_same_edge"], result["qualifying_after_days"], result["verdict"]),
                         (2, 4, "within_noise"))
        days[2]["avg_context_tokens"] = 120_000
        self.assertEqual(compute_delta(before, after, metric="avg_context_tokens")["overall"][0]["verdict"], "regressed")
        for row, value in zip(days, (400_000, 50_000, 50_000, 50_000)):
            row["avg_context_tokens"] = value
        self.assertEqual(compute_delta(before, after, metric="avg_context_tokens")["overall"][0]["verdict"],
                         "within_noise")

    def test_coverage_withholds_aggregate_and_preserves_matching_provider(self):
        before, after = snapshot(START), snapshot(START + 6 * DAY, context=60_000)
        for report in (before, after):
            report["providers"].append("antigravity")
            report["by_provider"]["antigravity"] = {"turns": 20 if report is before else 0}
            report["daily"]["by_provider"]["antigravity"] = {}
        after["coverage_status"] = "partial_coverage"
        report = compute_delta(before, after, metric="avg_context_tokens", partial_after=True)
        self.assertEqual(report["overall"][0]["reason"], "observed_provider_set_changed")
        self.assertEqual(report["by_provider"]["codex"][0]["verdict"], "improved")
        selected = compute_delta(before, after, metric="avg_context_tokens", providers=["codex"])
        self.assertEqual(selected["overall"][0]["verdict"], "improved")
        after["by_provider"]["antigravity"]["turns"] = 20
        self.assertEqual(compute_delta(before, after)["overall"][0]["reason"], "coverage_degraded")

    def test_saved_delta_withholds_degraded_provider_but_keeps_unaffected_provider(self):
        before, after = snapshot(START), snapshot(START + 6 * DAY, context=60_000)
        for report in (before, after):
            report["providers"].append("claude-code")
            report["by_provider"]["claude-code"] = deepcopy(report["by_provider"]["codex"])
            report["daily"]["by_provider"]["claude-code"] = deepcopy(report["daily"]["by_provider"]["codex"])
            report["coverage"]["claude-code"] = {**report["coverage"]["codex"], "files_scanned": 1}
        after["coverage_status"] = "partial_coverage"
        after["coverage"]["codex"]["parse_warnings"] = 1  # Older 0.3 marked this provider as observed.
        paths = [self.home / "before.json", self.home / "after.json"]
        for path, report in zip(paths, (before, after)):
            path.write_text(json.dumps(report), encoding="utf-8")
        before, after = map(load_snapshot, paths)
        kwargs = {"metric": "avg_context_tokens"}
        delta = compute_delta(before, after, **kwargs)
        self.assertEqual(delta["overall"][0]["reason"], "coverage_degraded")
        self.assertEqual(delta["by_provider"]["codex"][0]["reason"], "coverage_degraded")
        self.assertEqual(delta["by_provider"]["claude-code"][0]["verdict"], "improved")
        codex = compute_delta(before, after, providers=["codex"], **kwargs)
        self.assertEqual(codex["overall"][0]["reason"], "coverage_degraded")

    def test_metric_definitions_and_legacy_snapshot_disk_comparability(self):
        before, after = snapshot(START), snapshot(START + 6 * DAY, context=60_000)
        future = deepcopy(after)
        future["metric_definitions_version"] = str(int(METRIC_DEFINITIONS_VERSION) + 1)
        report = compute_delta(before, future)
        rows = {row["metric"]: row for row in report["overall"]}
        for key in ("friction_rate", "agent_or_env_rate"):
            self.assertEqual(rows[key]["reason"], "metric_definitions_changed")
        for key in ("transcript_total_mb", "transcript_max_session_mb"):
            self.assertEqual(rows[key]["verdict"], "not_comparable")
        legacy = deepcopy(before)
        legacy["schema_version"] = "0.2"
        del legacy["metric_definitions_version"]
        for row in [legacy["overall"], legacy["by_provider"]["codex"], *legacy["daily"]["overall"].values(),
                    *legacy["daily"]["by_provider"]["codex"].values()]:
            row["completed_tools"] = row.pop("completed_tool_calls")
            row["hook_denial_basis"] = "completed_tools"
            if "transcript_total_mb" in row:
                row["active_transcript_total_mb"] = row.pop("transcript_total_mb")
            for key in ("agent_or_env_rate", "main_cold_start_avg_context_tokens",
                        "main_cold_start_avg_cache_write_tokens", "strained_thread_rate"):
                row[key] = {"private-canary": "unchecked"}
            row["main_cold_start_context_count"] = "unchecked"
            del row["tool_latency_samples"]
        path = self.home / "legacy.json"
        path.write_text(json.dumps(legacy), encoding="utf-8")
        loaded = load_snapshot(path)
        self.assertNotIn("private-canary", json.dumps(loaded))
        rows = {row["metric"]: row for row in compute_delta(loaded, after)["overall"]}
        self.assertEqual(rows["friction_rate"]["reason"], "metric_definitions_changed")
        self.assertEqual(rows["avg_context_tokens"]["reason"], "metric_definitions_changed")
        self.assertEqual(rows["main_cold_start_avg_context_tokens"]["reason"], "schema_version_mismatch")
        self.assertEqual(rows["main_cold_start_avg_context_tokens"]["verdict"], "not_comparable")
        self.assertIsNone(rows["main_cold_start_avg_context_tokens"]["before"])
        self.assertEqual(rows["agent_or_env_rate"]["reason"], "schema_version_mismatch")
        self.assertEqual(rows["tool_latency_p50_ms"]["reason"], "metric_unavailable")
        older = {**after, "metric_definitions_version": "3"}
        old_rows = {row["metric"]: row for row in compute_delta(loaded, older)["overall"]}
        self.assertEqual(old_rows["avg_context_tokens"]["verdict"], "moved")

    def test_v4_delta_withholds_only_metrics_changed_for_each_provider(self):
        session = Session("sess_cc", "proj_cc", hooks=[HookMetric(START + 1, "Stop", "Stop", 15, False)])
        data = CollectedData({("claude-code", session.session_hash): session},
                             {"claude-code": Coverage([], status="observed")})
        claude = build_snapshot(data, "6d", START, START + 6 * DAY, ["claude-code"])
        codex = snapshot(START)
        for report, blocked, unchanged in (
            (claude, ("hook_latency_p50_ms", "hook_denial_rate"), ("avg_context_tokens", "friction_rate")),
            (codex, ("avg_context_tokens", "p95_context_tokens", "cache_hit_ratio", "cache_read_per_tool",
                     "cache_write_per_tool", "strained_thread_rate"),
             ("hook_denial_rate", "friction_rate", "tool_latency_p50_ms")),
        ):
            old = {**report, "metric_definitions_version": "3"}
            result = compute_delta(old, report)
            for scoped in [result["overall"], *result["by_provider"].values()]:
                rows = {row["metric"]: row for row in scoped}
                for key in blocked:
                    self.assertEqual((rows[key]["verdict"], rows[key]["reason"]),
                                     ("not_comparable", "metric_definitions_changed"), key)
                for key in unchanged:
                    self.assertNotEqual(rows[key]["reason"], "metric_definitions_changed", key)

    def test_single_pass_delta_and_frozen_stale_file_parity(self):
        pivot = datetime(2026, 1, 2, tzinfo=timezone.utc).timestamp()
        self.codex.mkdir(parents=True)
        thread = self.codex / "thread.jsonl"
        stale = self.codex / "stale.jsonl"
        events = (
            (pivot - 8 * DAY, "token_usage_record", {"usage": {"input_tokens": 500}}),
            (pivot - 2, "response_item", {"type": "function_call", "call_id": "late", "name": "Read"}),
            (pivot - 1, "token_usage_record", {"usage": {"input_tokens": 500}}),
            (pivot, "response_item", {"type": "function_call_output", "call_id": "late", "output": "done"}),
            (pivot + 1, "token_usage_record", {"usage": {"input_tokens": 500}}),
        )
        thread.write_text("".join(json.dumps({"timestamp": ts, "type": kind, "payload": payload}) + "\n"
                                  for ts, kind, payload in events), encoding="utf-8")
        os.utime(thread, (pivot + 8 * DAY, pivot + 8 * DAY))
        stale.write_text(json.dumps({"timestamp": pivot - 8 * DAY, "type": "token_usage_record",
                                     "payload": {"usage": {"input_tokens": 1000}}}) + "\n", encoding="utf-8")
        os.utime(stale, (pivot - 8 * DAY, pivot - 8 * DAY))
        adapter = CodexAdapter([self.codex], salt="fixture")
        before, after = Window(pivot - 7 * DAY, pivot), Window(pivot, pivot + 7 * DAY)
        with patch.object(adapter, "parse_file", wraps=adapter.parse_file) as parse:
            first, second = adapter.collect_windows(before, after)
        self.assertEqual(parse.call_count, 1)
        self.assertEqual(first.coverage["codex"].files_skipped_stale, 1)
        self.assertEqual(second.coverage["codex"].files_scanned, 1)
        self.assertEqual(len(next(iter(first.sessions.values())).pending), 1)
        self.assertEqual(second.tools[0].duration_ms, 2000)
        self.assertEqual([turn.is_cold_start for turn in first.turns + second.turns], [False, False])
        stale.unlink()
        for window, result in ((before, first), (after, second)):
            individual = adapter.collect(window.since, window.until)
            self.assertEqual(individual.sessions, result.sessions)
        os.utime(thread, (before.since - 3600, before.since - 3600))
        self.assertEqual(adapter.collect(before.since, before.until).coverage["codex"].files_scanned, 1)
        with patch.object(CodexAdapter, "parse_file", autospec=True, side_effect=CodexAdapter.parse_file) as parse:
            with patch("harness_doctor.cli.time.time", return_value=after.until):
                self.assertEqual(self.cli("delta", "--at", "2026-01-02", "--providers", "codex", "--json")[0], 0)
            self.assertEqual(parse.call_count, 1)

    def test_single_pass_quota_samples_stay_in_their_window(self):
        self.codex.mkdir(parents=True)
        events = [
            {"timestamp": ts, "type": "event_msg", "payload": {
                "type": "token_count", "info": {"last_token_usage": {"input_tokens": 50}},
                "rate_limits": {"primary": {"window_minutes": 300, "used_percent": used}},
            }}
            for ts, used in ((START - 1, 5), (START, 100), (START + DAY, 10))
        ]
        path = self.codex / "quota.jsonl"
        path.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
        os.utime(path, (START + DAY, START + DAY))
        adapter = CodexAdapter([self.codex], salt="fixture")
        windows = Window(START - DAY, START), Window(START, START + DAY)
        for window, data, expected in zip(windows, adapter.collect_windows(*windows), ((5, 0), (100, 1))):
            self.assertEqual(data.sessions, adapter.collect(window.since, window.until).sessions)
            report = build_snapshot(data, "1d", window.since, window.until, ["codex"])
            quota = report["consumption"]["by_provider"]["codex"]["quota"]
            self.assertEqual((quota["max_used_percent"], quota["limit_hits"]), expected)

    def test_session_rankings_match_snapshot_for_every_sort_and_limit(self):
        from harness_doctor.cli import SORTS
        from harness_doctor.metrics import rank_sessions

        # Exercise cross-provider ties, zero vs missing rates, unknown models,
        # mixed window sources, and inference from a different thread.
        providers = ["codex", "claude-code", "antigravity"]
        data = CollectedData(coverage={provider: Coverage([], status="observed") for provider in providers})
        for i in reversed(range(19)):
            provider = providers[i % len(providers)]
            session = Session(f"s{i}", "project", transcript_bytes=(i % 4) * 1700, first_seen_ts=START)
            data.sessions[provider, session.session_hash] = session
            for j in range(i % 5):
                tokens = 250_000 if i == 11 else (i % 4) * 45_000
                session.turns.append(TurnMetric(
                    START + j, "unknown" if i == 6 else "gpt-5", tokens, 500 * (i % 3), 0, 3,
                    declared_window=300_000 if j == 2 else 0, is_cold_start=j == 0,
                ))
            for j in range(i % 4):
                category = [None, "permission_denied", "timeout"][(i + j) % 3]
                session.tools.append(ToolMetric(START + j, "Read", 4.5, category))
            session.pending.append(START + i)

        class SuccessfulTool(ToolMetric):
            # Check parity with the summary if a provider ever classifies a
            # recovered error without counting the completed call as failed.
            @property
            def is_error(self):
                return False

        for provider in providers:
            tied = Session("tied", "project", first_seen_ts=START)
            tool_type = SuccessfulTool if provider == "codex" else ToolMetric
            category = "permission_denied" if provider == "codex" else None
            tied.tools.append(tool_type(START, "Read", 3.0, category))
            data.sessions[provider, tied.session_hash] = tied
        snapshot = build_snapshot(data, "1d", START, START + DAY, providers)
        end = snapshot["window"]["until_utc"]
        with patch("harness_doctor.cli._collect", return_value=[data]), patch(
            "harness_doctor.cli.build_snapshot", side_effect=AssertionError("sessions built a diagnosis")
        ):
            for sort, metric in SORTS.items():
                ranked = sorted(snapshot["sessions"], key=lambda row: (
                    row[metric] is not None, row[metric] or 0, row["turns"],
                ), reverse=True)
                for limit in (0, 1, 7, 25):
                    with self.subTest(sort=sort, limit=limit):
                        code, out, err = self.cli("sessions", "--sort", sort, "--limit", str(limit),
                                                  "--window", "1d", "--until", end, "--json")
                        self.assertEqual((code, err), (0, ""))
                        report = json.loads(out)
                        for key in ("schema_version", "window", "coverage_status", "coverage"):
                            self.assertEqual(report[key], snapshot[key])
                        self.assertEqual(report["sessions"], ranked[:limit])

        # Both calls succeeded. At limit one the thread with more turns wins.
        pair = CollectedData({(name, "tied"): data.sessions[name, "tied"] for name in providers[:2]},
                             data.coverage)
        pair.sessions["claude-code", "tied"].turns.append(TurnMetric(START, "model", 10, 0, 0, 0))
        rows = build_snapshot(pair, "1d", START, START + DAY, providers)["sessions"]
        self.assertEqual([row["friction_rate"] for row in rows], [0, 0])
        self.assertEqual(rank_sessions(pair, START + DAY, "friction_rate", 1),
                         [max(rows, key=lambda row: row["turns"])])

    def test_context_defaults_and_cold_start_finding_use_main_threads(self):
        for model, expected in {
            "claude-opus-5-5": 1_000_000, "claude-opus-5.5": 1_000_000,
            "claude-opus-5-6": 1_000_000, "claude-opus-5": 1_000_000, "claude-opus-5-20260801": 1_000_000,
            "claude-opus-4-6": 1_000_000, "claude-opus-4-5-20251101": 200_000, "claude-opus-4-20250514": 200_000,
            "claude-fable-5-2": 1_000_000, "claude-mythos-5-2": 1_000_000,
            "claude-sonnet-5-5": 200_000, "claude-haiku-5-5": 200_000,
            "gpt-6.2-astra": 200_000, "gpt-6.2-sol": 200_000, "gpt-6-luna": 200_000,
            "gemini-4-neon-high": 1_000_000, "model_0a1b2c3d": 0,
        }.items():
            self.assertEqual(_context_default(model), expected)
        turn_main = TurnMetric(START, "gpt-6-luna", 10_000, 0, 0, 0, is_cold_start=True)
        turn_sub = TurnMetric(START, "gpt-6-luna", 100_000, 0, 20_000, 0, is_cold_start=True)
        sessions = {
            ("codex", "main"): Session("main", "proj", turns=[turn_main]),
            ("codex", "sub"): Session("sub", "proj", turns=[turn_sub], kind="subagent"),
        }
        data = CollectedData(sessions, {"codex": Coverage([], status="observed")})
        report = build_snapshot(data, "24h", START, START + DAY, ["codex"])
        self.assertEqual(report["overall"]["subagent_cold_start_avg_cache_write_tokens"], 20_000)
        self.assertNotIn("cold-start", [finding.id for finding in diagnose_snapshot(report)])
        turn_main.input_tokens = 53_492
        report = build_snapshot(data, "24h", START, START + DAY, ["codex"])
        self.assertNotIn("cold-start", [finding.id for finding in diagnose_snapshot(report)])
        profile = apply_overrides(None, [parse_override("codex.cold_start=45000:target")])
        finding = next(finding for finding in diagnose_snapshot(report, thresholds=profile) if finding.id == "cold-start")
        self.assertEqual((finding.observed, finding.threshold, finding.denominator), (53_492, 45_000, 1))
        self.assertEqual(finding.verify.command, "harness-doctor doctor --window 1h --providers codex")
        self.assertIsNone(finding.verify.earliest_date)

    def test_cold_start_targets_largest_measured_contributor_and_explains_unknown_remainder(self):
        report = snapshot(START)
        row = report["by_provider"]["codex"]
        row.update({COLD_P50: 68_000, "main_cold_start_avg_context_tokens": 10_000, "main_cold_start_context_count": 25})
        inventory = {
            "rules": {"tokens_estimate": 1700}, "skills": {"description_tokens_estimate": 2600},
            "mcp": {"count": 12},
        }
        shared = {"description_tokens_estimate": 3900}
        report["cold_start_inventory"] = {
            "by_provider": {"codex": inventory}, "shared_skills": shared,
        }
        finding, = diagnose_snapshot(report)
        self.assertIn("outside user rules", finding.levers[0].action)
        self.assertEqual(finding.culprits[0]["mcp_servers"], 12)
        self.assertEqual(finding.culprits[0]["estimated_inventory_pct_of_cold_start"], 12.1)
        self.assertIn("Built-in prompts, project configuration, plugins", finding.evidence_note)
        self.assertIsNotNone(finding.deletion_safety_check)

        inventory["skills"]["description_tokens_estimate"] = 10_000
        shared["description_tokens_estimate"] = 12_000
        finding, = diagnose_snapshot(report)
        self.assertEqual(finding.levers[0].target_config_logical_path, "~/.agents/skills")
        self.assertIn("skill description", finding.levers[0].action)

        inventory["rules"]["tokens_estimate"] = 25_000
        finding, = diagnose_snapshot(report)
        self.assertIn("shorter user rule", finding.levers[0].action)
        self.assertNotIn("Most cold-start tokens", finding.evidence_note)

    def test_model_capacity_inference_applies_across_threads(self):
        s_high = Session("high", "proj", turns=[TurnMetric(START, "claude-haiku-5-5", 350_000, 0, 0, 0)])
        s_mid = Session("mid", "proj", turns=[TurnMetric(START + 1, "claude-haiku-5-5", 190_000, 0, 0, 0)])
        data = CollectedData(
            {("claude-code", "high"): s_high, ("claude-code", "mid"): s_mid},
            {"claude-code": Coverage([], status="observed")},
        )
        report = build_snapshot(data, "24h", START, START + DAY, ["claude-code"])
        by_hash = {row["session_hash"]: row for row in report["sessions"]}
        self.assertEqual(by_hash["high"]["context_window_tokens"], 1_000_000)
        self.assertEqual(by_hash["mid"]["context_window_tokens"], 1_000_000)
        self.assertEqual(by_hash["mid"]["window_source"], "inferred")
        self.assertEqual(report["by_provider"]["claude-code"]["strained_threads"], 0)
        self.assertEqual(report["by_provider"]["claude-code"]["strained_thread_rate"], 0.0)

    def test_at_mode_shared_parse_warnings_withhold_verdict(self):
        pivot = datetime(2026, 1, 8, tzinfo=timezone.utc).timestamp()
        self.codex.mkdir(parents=True)
        claude_proj = self.home / "claude_cfg" / "projects" / "proj"
        claude_proj.mkdir(parents=True)

        codex_lines = []
        claude_lines = []
        for offset in range(-7, 7):
            day_ts = pivot + offset * DAY
            for n in range(25):
                ts = day_ts + n * 10
                codex_lines.append(json.dumps({
                    "timestamp": ts, "type": "token_usage_record",
                    "payload": {"usage": {"input_tokens": 2000}},
                }))
                if offset < 0:
                    claude_lines.append(json.dumps({
                        "type": "assistant", "timestamp": ts, "sessionId": f"c_{offset}",
                        "message": {"id": f"m_{offset}_{n}", "model": "claude-sonnet-5-5",
                                    "usage": {"input_tokens": 2000, "output_tokens": 10}, "content": []},
                    }))
                elif n < 20:
                    claude_lines.append(json.dumps({
                        "type": "assistant", "timestamp": ts, "sessionId": f"c_{offset}",
                        "message": {"id": f"m_{offset}_{n}", "model": "claude-sonnet-5-5",
                                    "usage": {"input_tokens": 1000, "output_tokens": 10}, "content": []},
                    }))
                else:
                    claude_lines.append("{corrupted json line in after window")

        (self.codex / "codex.jsonl").write_text("\n".join(codex_lines) + "\n", encoding="utf-8")
        (claude_proj / "claude.jsonl").write_text("\n".join(claude_lines) + "\n", encoding="utf-8")
        os.utime(self.codex / "codex.jsonl", (pivot + 7 * DAY, pivot + 7 * DAY))
        os.utime(claude_proj / "claude.jsonl", (pivot + 7 * DAY, pivot + 7 * DAY))

        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.home / "claude_cfg")}), \
             patch("harness_doctor.cli.time.time", return_value=pivot + 7 * DAY):
            code, output, err = self.cli(
                "delta", "--at", "2026-01-08", "--days", "7",
                "--providers", "claude-code,codex", "--metric", "avg_context_tokens", "--json",
            )
        self.assertEqual((code, err), (0, ""))
        report = json.loads(output)
        self.assertEqual(report["overall"][0]["verdict"], "not_comparable")
        self.assertEqual(report["overall"][0]["reason"], "coverage_degraded")
        self.assertEqual(report["by_provider"]["claude-code"][0]["verdict"], "not_comparable")
        self.assertEqual(report["by_provider"]["claude-code"][0]["reason"], "coverage_degraded")
        self.assertEqual(report["by_provider"]["codex"][0]["verdict"], "within_noise")

    def test_context_finding_and_verification_measure_the_same_thread_rate(self):
        def report(start, strained):
            sessions = {}
            for index in range(26):
                model = "model_01234567" if index == 25 else "gpt-6-luna"
                context = 190_000 if index < strained else 10_000
                turns = [TurnMetric(start + day * DAY + index, model, context, 0, 0, 0) for day in range(6)]
                sessions["codex", str(index)] = Session(str(index), "proj", turns=turns)
            data = CollectedData(sessions, {"codex": Coverage([], status="observed")})
            return build_snapshot(data, "6d", start, start + 6 * DAY, ["codex"])

        before, after = report(START, 6), report(START + 6 * DAY, 1)
        finding, = diagnose_snapshot(before)
        self.assertEqual((finding.id, finding.observed, finding.threshold, finding.denominator, finding.unit),
                         ("ctx-bloat", 6 / 25, .20, 25, "rate"))
        self.assertIn("model defaults", finding.evidence_note)
        self.assertIsNone(finding.deletion_safety_check)
        delta = compute_delta(before, after, metric=finding.verify.metric)
        row = next(row for row in delta["overall"] if row["role"] == "primary")
        self.assertEqual((row["metric"], row["before"], row["after"], row["observations_before"], row["verdict"]),
                         ("strained_thread_rate", 6 / 25, 1 / 25, 25, "improved"))
        self.assertEqual((row["qualifying_baseline_days"], row["qualifying_after_days"]), (6, 6))

    def test_hook_findings_have_distinct_ids_and_only_disabling_has_safety_check(self):
        session = Session("test", "proj", hooks=[HookMetric(START, "Stop", "Stop", 300, i < 3) for i in range(10)])
        data = CollectedData({("codex", "test"): session}, {"codex": Coverage([], status="observed")})
        report = build_snapshot(data, "24h", START, START + DAY, ["codex"])
        findings = {finding.id: finding.as_dict() for finding in diagnose_snapshot(report)}
        self.assertEqual(set(findings), {"hook-latency", "hook-denials"})
        self.assertIn("deletion_safety_check", findings["hook-latency"])
        self.assertNotIn("deletion_safety_check", findings["hook-denials"])

    def test_invalid_snapshots_and_arguments_return_sanitized_json(self):
        private = self.home / "private-user-canary.json"
        other = self.home / "valid.json"
        other.write_text(json.dumps(snapshot(START)), encoding="utf-8")
        for content in ("", "{}", "[]", "{private-user-canary", '{"schema_version":"0.1"}'):
            private.write_text(content, encoding="utf-8")
            code, out, err = self.cli("delta", str(private), str(other), "--json")
            self.assertEqual(code, 2)
            self.assertIn("error", json.loads(out))
            self.assertNotIn("private-user-canary", out + err)
            self.assertNotIn("Traceback", err)
            self.assertEqual(len(err.splitlines()), 1)
        code, out, err = self.cli("doctor", "--window", "private-user-canary", "--json")
        self.assertEqual(code, 2)
        self.assertIn("error", json.loads(out))
        self.assertNotIn("private-user-canary", out + err)
        code, out, err = self.cli("sessions", "--sort", "private-user-canary", "--json")
        self.assertEqual(code, 2)
        for value in ("context", "max_context", "context_share", "cache", "friction", "errors", "disk", "turns"):
            self.assertIn(value, json.loads(out)["error"])
        self.assertNotIn("private-user-canary", out + err)
        for option in ("--html", "--reveal-local", "--thresholds"):
            self.assertEqual(self.cli("doctor", option, "--json")[0], 2)

    def test_codex_quota_and_consumption_summary_redacts_credits_and_computes_pace(self):
        ts = START + 2 * DAY
        window_minutes = 7 * 24 * 60
        resets_at = ts + int(0.70 * window_minutes * 60)  # 30% elapsed -> 60% used = 2.0x pace
        records = [
            {"timestamp": ts + idx, "type": "token_usage_record",
             "payload": {"model": "gpt-6-luna", "usage": {"input_tokens": 25_000, "cached_input_tokens": 15_000, "output_tokens": 1_000}}}
            for idx in range(12)
        ]
        records.append({
            "timestamp": ts + 20, "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {"last_token_usage": {"input_tokens": 25_000, "cached_input_tokens": 15_000, "output_tokens": 1_000}},
                "rate_limits": {
                    "plan_type": "pro",
                    "limit_name": "PRIVATE_LIMIT_NAME_CANARY",
                    "primary": {"used_percent": 60.0, "window_minutes": window_minutes, "resets_at": resets_at},
                    "credits": {"has_credits": True, "balance": "CANARY_BALANCE_999"},
                },
            },
        })
        self.codex.mkdir(parents=True)
        (self.codex / "quota.jsonl").write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
        with patch("harness_doctor.cli.time.time", return_value=ts + 120):
            code, out, err = self.cli("doctor", "--window", "24h", "--providers", "codex", "--errors", "--json")
        self.assertEqual((code, err), (0, ""))
        self.assertLess(len(out.encode("utf-8")), 8000)
        for canary in ("CANARY_BALANCE_999", "PRIVATE_LIMIT_NAME_CANARY", "credits"):
            self.assertNotIn(canary, out)
        compact = json.loads(out)
        codex_cons = compact["consumption"]["by_provider"]["codex"]
        self.assertEqual(codex_cons["status"], "fast")
        self.assertEqual(codex_cons["quota_used_pct"], 60.0)
        self.assertAlmostEqual(codex_cons["quota_pace"], 2.0)
        pace = next(f for f in compact["findings"] if f["id"] == "usage-pace")
        self.assertEqual(pace["observed"], 2.0)
        self.assertNotIn("root_cause", pace["culprits"][0])
        self.assertEqual(pace["title"], "High observed quota use")
        self.assertNotIn("omitted", compact)

    def test_set_strips_unknown_baseline_and_window_keys(self):
        self.codex.mkdir(parents=True)
        tpath = self.home / "thresholds.json"
        tpath.write_text(json.dumps({
            "schema": "harness-doctor.thresholds/1", "mode": "strict",
            "metric_definitions_version": METRIC_DEFINITIONS_VERSION,
            "calibrated_window": {"label": "7d", "since_utc": "2026-01-01T00:00:00Z",
                                  "until_utc": "2026-01-08T00:00:00Z", "duration_hours": 168,
                                  "prompt_CANARY": "secret prompt", "nested": {"x": 1}},
            "thresholds": {"global": {}, "by_provider": {}},
            "baseline": {"overall": {"tokens_per_day": 10, "PRIVATE_CANARY": 5},
                         "by_provider": {"codex": {"friction_rate": 0.01, "extra_metric": 2}}},
        }), encoding="utf-8")
        code, out, err = self.cli("doctor", "--window", "24h", "--providers", "codex", "--thresholds", str(tpath),
                                  "--set", "codex.cold_start=20000:target", "--json")
        # The window has no transcripts (exit 3), but --set still saves the profile.
        self.assertEqual((code, err), (3, ""))
        saved = json.loads(tpath.read_text(encoding="utf-8"))
        self.assertEqual(saved["calibrated_window"], {"label": "7d", "since_utc": "2026-01-01T00:00:00Z",
                                                      "until_utc": "2026-01-08T00:00:00Z", "duration_hours": 168})
        self.assertEqual(saved["baseline"], {"overall": {"tokens_per_day": 10.0},
                                             "by_provider": {"codex": {"friction_rate": 0.01}}})
        self.assertNotIn("CANARY", tpath.read_text(encoding="utf-8"))

    def test_calibrate_and_set_override_thresholds_and_detect_harness_vs_workload_burn(self):
        claude_dir = self.home / "claude_cfg"
        claude_dir.mkdir(parents=True)
        self.codex.mkdir(parents=True)
        now = START + 10 * DAY

        def write_history(base_ts: float, days: int, *, claude_turns_per_day: int, cold: int, ctx: int, err_count: int = 0):
            (claude_dir / "projects").mkdir(parents=True, exist_ok=True)
            for p in (claude_dir / "projects").glob("*.jsonl"):
                p.unlink()
            by_session: dict[str, list[dict]] = {}
            codex_records = []
            for d in range(days):
                day_ts = base_ts + d * DAY
                for n in range(claude_turns_per_day):
                    tid = f"t_{int(base_ts)}_{d}_{n // 5}"
                    bucket = by_session.setdefault(tid, [])
                    inp = cold if n % 5 == 0 else ctx
                    bucket.append({
                        "type": "assistant", "timestamp": day_ts + n * 10, "sessionId": tid,
                        "message": {"id": f"m_{d}_{n}", "model": "claude-sonnet-5-5",
                                    "usage": {"input_tokens": inp, "cache_read_input_tokens": 0, "output_tokens": 200},
                                    "content": [{"type": "tool_use", "id": f"c_{d}_{n}", "name": "Read"}]},
                    })
                    is_err = d == days - 1 and n < err_count
                    bucket.append({
                        "type": "user", "timestamp": day_ts + n * 10 + 1, "sessionId": tid,
                        "message": {"content": [{
                            "type": "tool_result", "tool_use_id": f"c_{d}_{n}",
                            "is_error": is_err,
                            "content": "Error: permission denied" if is_err else "ok",
                        }]},
                    })
                for n in range(25):
                    codex_records.append({
                        "timestamp": day_ts + n * 10, "type": "token_usage_record",
                        "payload": {"model": "gpt-6-luna", "usage": {"input_tokens": 20_000, "cached_input_tokens": 10_000, "output_tokens": 100}},
                    })
            for tid, bucket in by_session.items():
                (claude_dir / "projects" / f"{tid}.jsonl").write_text(
                    "\n".join(json.dumps(r) for r in bucket) + "\n", encoding="utf-8",
                )
            (self.codex / "work.jsonl").write_text("\n".join(json.dumps(r) for r in codex_records) + "\n", encoding="utf-8")

        write_history(START, 7, claude_turns_per_day=20, cold=20_000, ctx=20_000)
        tpath = self.home / "custom-thresholds.json"
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(claude_dir)}), \
             patch("harness_doctor.cli.time.time", return_value=START + 7 * DAY):
            code, out, err = self.cli("doctor", "--window", "7d", "--providers", "claude-code,codex",
                                      "--calibrate", "--thresholds", str(tpath), "--json")
        self.assertEqual((code, err), (0, ""))
        self.assertTrue(tpath.is_file())
        saved = json.loads(tpath.read_text(encoding="utf-8"))
        self.assertEqual(saved["thresholds"]["by_provider"]["claude-code"][COLD_P50]["intent"], "guardrail")
        self.assertEqual(saved["thresholds"]["by_provider"]["claude-code"][COLD_P50]["value"], 25_000)

        # User target override triggers finding below default 45k, and =off disables check.
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(claude_dir)}), \
             patch("harness_doctor.cli.time.time", return_value=START + 7 * DAY):
            code, out, err = self.cli(
                "doctor", "--window", "24h", "--providers", "claude-code,codex",
                "--thresholds", str(tpath),
                "--set", "claude-code.cold_start=15000:target",
                "--set", "codex.cold_start=off", "--json",
            )
        self.assertEqual((code, err), (0, ""))
        compact = json.loads(out)
        cold = next(f for f in compact["findings"] if f["id"] == "cold-start")
        self.assertEqual((cold["provider"], cold["threshold"], cold["threshold_source"], cold["threshold_intent"]),
                         ("claude-code", 15_000.0, "user", "target"))

        # Harness-related fast burn: steady 20 turns/day, bloated 60k tokens/turn -> 3.0x burn without volume spike.
        write_history(now - 24 * 3600, 1, claude_turns_per_day=20, cold=60_000, ctx=60_000)
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(claude_dir)}), \
             patch("harness_doctor.cli.time.time", return_value=now):
            code, out, err = self.cli("doctor", "--window", "24h", "--providers", "claude-code", "--thresholds", str(tpath), "--json")
        self.assertEqual((code, err), (0, ""))
        c_row = json.loads(out)["consumption"]["by_provider"]["claude-code"]
        self.assertEqual((c_row["status"], c_row["root_cause"]), ("fast", "harness_related"))
        self.assertIn("cold_start_bloat", c_row["drivers"])

        # Workload-driven fast burn: 2.5x turns/day, healthy 20k tokens/turn -> workload_driven, zero drivers.
        write_history(now - 24 * 3600, 1, claude_turns_per_day=50, cold=20_000, ctx=20_000)
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(claude_dir)}), \
             patch("harness_doctor.cli.time.time", return_value=now):
            code, out, err = self.cli("doctor", "--window", "24h", "--providers", "claude-code",
                                      "--thresholds", str(tpath), "--set", "claude-code.cold_start=30000:guardrail", "--json")
        self.assertEqual((code, err), (0, ""))
        compact = json.loads(out)
        c_row = compact["consumption"]["by_provider"]["claude-code"]
        self.assertEqual((c_row["status"], c_row["root_cause"], c_row.get("drivers", [])), ("fast", "workload_driven", []))
        pace = next(f for f in compact["findings"] if f["id"] == "usage-pace")
        self.assertEqual("Review workload and model choice", pace["levers"][0]["action"])

        # Mixed fast burn: more turns per day and more tokens per turn, with permission friction churn.
        write_history(now - 24 * 3600, 1, claude_turns_per_day=45, cold=25_000, ctx=25_000, err_count=10)
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(claude_dir)}), \
             patch("harness_doctor.cli.time.time", return_value=now):
            code, out, err = self.cli("doctor", "--window", "24h", "--providers", "claude-code", "--thresholds", str(tpath), "--json")
        self.assertEqual((code, err), (0, ""))
        c_row = json.loads(out)["consumption"]["by_provider"]["claude-code"]
        self.assertEqual((c_row["status"], c_row["root_cause"]), ("fast", "mixed"))
        self.assertIn("retry_churn", c_row["drivers"])

    def test_calibration_caps_guardrails_and_uses_active_days(self):
        baseline = snapshot(START, days=7, count=25, context=20_000)
        stats = baseline["by_provider"]["codex"]
        stats.update({COLD_P50: 44_000, "avg_context_tokens": 330_000, "friction_rate": .26})
        days = baseline["daily"]["by_provider"]["codex"]
        first, second, inactive = list(days)[:3]
        last_day = days[first] | {"non_cache_tokens_sum": 600_000, "total_tokens_sum": 2_000_000,
                                  "subagent_turns": 5, "compactions": 2}
        days.clear()
        days.update({first: last_day, second: last_day | {"non_cache_tokens_sum": 200_000},
                     inactive: last_day | {"turns": 0, "completed_tool_calls": 200}})
        profile, notes = calibrate_profile(baseline)
        self.assertEqual(profile["baseline"]["by_provider"]["codex"]["non_cache_tokens_per_day"], 400_000)
        self.assertEqual(profile["baseline"]["by_provider"]["codex"]["active_day_max_non_cache"], 600_000)
        self.assertEqual(profile["baseline"]["by_provider"]["codex"]["subagent_turn_share"], .2)
        self.assertEqual(profile["baseline"]["by_provider"]["codex"]["compaction_rate"], .08)
        rules = profile["thresholds"]["by_provider"]["codex"]
        self.assertEqual([rules[key]["value"] for key in (COLD_P50, "avg_context_tokens", "friction_rate")],
                         [45_000, 250_000, .08])
        self.assertTrue(any("--set codex.friction_rate=0.26:guardrail" in note for note in notes))
        manual = apply_overrides(profile, [parse_override("codex.friction_rate=.4:guardrail")])
        updated, _ = calibrate_profile(baseline, manual)
        self.assertEqual(updated["thresholds"]["by_provider"]["codex"]["friction_rate"]["value"], .4)

    def test_rolling_calibration_weights_partial_utc_dates_and_excludes_idle_dates(self):
        since = START + DAY / 4
        until = since + 7 * DAY
        for idle in (False, True):
            with self.subTest(idle=idle):
                session = Session("sess_rolling", "proj")
                for day in range(8):
                    if idle and day == 4:
                        continue
                    timestamp = START + day * DAY + (DAY / 4 if day == 0 else 0)
                    for n in range(14):
                        session.turns.append(TurnMetric(timestamp + n, "gpt-5", 99, 50, 0, 1))
                        session.tools.append(ToolMetric(timestamp + n, "Read", 25, None))
                session.tools.append(ToolMetric(until - DAY / 4 - DAY * 3 + 100, "Read", 25, None))
                data = CollectedData({("codex", "sess_rolling"): session},
                                     {"codex": Coverage([], status="observed")})
                report = build_snapshot(data, "7d", since, until, ["codex"])
                self.assertEqual(len(report["daily"]["overall"]), 8)
                cons = report["consumption"]["by_provider"]["codex"]
                profile, _ = calibrate_profile(report)
                assessed = evaluate_consumption(report, profile)["by_provider"]["codex"]
                self.assertEqual(cons["active_day_equivalents"], 6 if idle else 7)
                self.assertEqual(cons["turns_per_day"], round((98 if idle else 112) / (6 if idle else 7), 2))
                if idle:
                    self.assertEqual(cons["calls_per_day"], cons["turns_per_day"])
                self.assertEqual([assessed[key] for key in ("burn_vs_baseline", "total_vs_baseline",
                                                            "non_cache_vs_baseline", "volume_vs_baseline")],
                                 [1.0, 1.0, 1.0, 1.0])

    def test_consumption_requires_active_day_peak_and_gates_pace_per_slot(self):
        current = snapshot(START, days=1, count=259, context=18_000)
        row = current["by_provider"]["codex"]
        row.update({COLD_P50: 100_000, "main_cold_start_context_count": 20,
                    "friction_rate": .30, "friction_errors": 60,
                    "compactions": 4, "subagent_cold_start_count": 12})
        baseline = apply_overrides(None, [
            parse_override("codex.burn_ratio=1.2:target"), parse_override("codex.quota_pace=1.2:target"),
        ])
        base = {"non_cache_tokens_per_day": 100_000, "active_day_max_non_cache": 300_000,
                "turns_per_day": 100, "calls_per_day": 100, "subagent_turn_share": .35}
        baseline["baseline"]["by_provider"]["codex"] = base
        cons = current["consumption"]["by_provider"]["codex"]
        cons.update({"non_cache_tokens_per_day": 247_000, "subagent_turn_share": .46})
        quota = {"max_used_percent": 16.0, "max_pace_ratio": 3.0, "limit_hits": 0,
                 "slots": {"primary": {"used_percent": 16, "pace_ratio": .8},
                           "secondary": {"used_percent": 3, "pace_ratio": 3.0}}}
        cons["quota"] = quota

        def check():
            return evaluate_consumption(current, baseline)["by_provider"]["codex"]

        self.assertEqual(check()["status"], "normal")
        base["active_day_max_non_cache"] = 246_000
        actual = check()
        self.assertEqual((actual["burn_vs_baseline"], actual["volume_vs_baseline"]), (2.47, 2.59))
        self.assertEqual((actual["status"], actual["root_cause"], actual["drivers"]),
                         ("budget_exceeded", "workload_driven", []))
        cons["non_cache_tokens_per_day"] = 400_000
        self.assertNotIn("subagent_fanout", check()["drivers"])
        self.assertNotIn("context_cache_thrash", check()["drivers"])
        row["compactions"] = 6
        cons["subagent_turn_share"] = .51
        self.assertIn("subagent_fanout", check()["drivers"])
        self.assertIn("context_cache_thrash", check()["drivers"])
        cons["non_cache_tokens_per_day"] = 100_000
        quota["slots"]["secondary"]["used_percent"] = 15.0
        self.assertEqual(check()["alert_pace_ratio"], 3.0)
        quota["slots"]["secondary"]["used_percent"] = 3.0
        quota["limit_hits"] = 1
        self.assertEqual(check()["status"], "budget_exceeded")

    def test_heavy_expanded_compact_json_preserves_consumption_and_attribution(self):
        providers = ["claude-code", "codex", "antigravity"]
        sessions = {}
        coverage = {}
        for p_idx, provider in enumerate(providers):
            coverage[provider] = Coverage(
                [f"/logs/{provider}.jsonl"], files_scanned=25 + p_idx, files_skipped_stale=100 + p_idx, status="observed",
            )
            for s_idx in range(4):
                sid = f"sess_{p_idx}_{s_idx}"
                sess = Session(sid, f"proj_{p_idx}_{s_idx}", transcript_bytes=25_000_000, first_seen_ts=START)
                for n in range(12):
                    ts = START + n * 60
                    sess.turns.append(TurnMetric(ts, "claude-opus-5-5" if p_idx == 0 else "gpt-6-luna",
                                                 190_000, 150_000, 10_000, 500, is_cold_start=(n == 0)))
                    tool_name = "Bash" if n < 4 else f"mcp_srv_a{n:05d}"
                    cat = "bash_parser_block" if n % 3 == 0 else "permission_denied"
                    reason = "bash_var_uncheckable" if n % 3 == 0 else "approval_required"
                    sess.tools.append(ToolMetric(ts, tool_name, 12.0, cat, block_reason=reason))
                sessions[(provider, sid)] = sess
        data = CollectedData(sessions, coverage)
        snap = build_snapshot(data, "24h", START, START + DAY, providers)
        snap["recovery"] = None
        snap["cold_start_inventory"] = cold_start_inventory(providers, 100, data, "heavy-compact-salt")
        for provider in providers:
            inv_prov = snap["cold_start_inventory"]["by_provider"][provider]
            inv_prov["skills"]["names"] = [f"{provider}-long-skill-name-{i:02d}" for i in range(12)]
        snap["privacy"]["mode"] = "local_labels"
        consumption = evaluate_consumption(snap, None)
        findings = diagnose_snapshot(snap, consumption=consumption)
        threads = top_threads(snap)
        self.assertEqual(len(findings), 3)
        self.assertEqual(len(threads), 3)
        snap["calibration_notes"] = ["Long calibration note " * 600] * 3
        snap["local_sessions"] = [{"session_hash": str(n), "transcript_path": "long-path" * 1_000} for n in range(3)]

        raw = compact_json(snap, findings, threads, expanded=True, consumption=consumption)
        self.assertLess(len(raw.encode("utf-8")), 8000)
        self.assertLess(len(raw.replace("\n", "\r\n").encode("utf-8")), 8000)
        compact = json.loads(raw)
        self.assertEqual(set(compact["consumption"]["by_provider"]), set(providers))
        attr = compact["error_attribution"]
        self.assertEqual((attr["stop_hook_runs"], attr["stop_hook_denials"]), (0, 0))
        self.assertTrue(attr["by_tool"])
        self.assertTrue(attr["top_error_sessions"])
        self.assertTrue({"calibration_notes", "local_sessions"} <= set(compact["omitted"]))
        self.assertNotIn("consumption.by_provider", compact["omitted"])
        self.assertEqual(attr["top_block_reasons"]["bash_var_uncheckable"], 48)
        self.assertEqual(attr["top_block_reasons"]["approval_required"], 96)

    def test_stale_thresholds_ignore_old_calibrated_rules_and_usage_pace_avoids_unrelated_reasons(self):
        legacy_file = self.home / "legacy-thresholds.json"
        legacy_file.write_text(json.dumps({
            "schema": "harness-doctor.thresholds/1",
            "mode": "strict",
            "calibrated_window": {"label": "7d", "duration_hours": 168.0},
            "thresholds": {
                "global": {},
                "by_provider": {"claude-code": {
                    "main_cold_start_avg_context_tokens": {"value": 92_000, "intent": "guardrail"},
                    "friction_rate": {"value": 0.015, "intent": "guardrail"},
                    "avg_context_tokens": {"value": 150_000, "intent": "target", "source": "user"},
                }},
            },
            "baseline": {"overall": {}, "by_provider": {"claude-code": {
                "non_cache_tokens_per_day": 100_000, "turns_per_day": 100,
            }}},
        }), encoding="utf-8")
        from harness_doctor.thresholds import load_thresholds, resolve_threshold
        profile = load_thresholds(legacy_file, explicit=True)
        self.assertTrue(is_stale_profile(profile))
        self.assertEqual(resolve_threshold(profile, "claude-code", COLD_P50), (45_000.0, "default", "default"))
        self.assertEqual(resolve_threshold(profile, "claude-code", "friction_rate"), (0.08, "default", "default"))
        self.assertEqual(resolve_threshold(profile, "claude-code", "avg_context_tokens"), (150_000.0, "user", "target"))

        base = snapshot(START, days=7, count=20, context=20_000, provider="claude-code")
        cons = evaluate_consumption(base, profile)
        self.assertTrue(cons["stale_profile"])
        self.assertFalse(cons["calibrated"])
        refreshed, _ = calibrate_profile(base, profile)
        self.assertFalse(is_stale_profile(refreshed))
        self.assertNotIn("main_cold_start_avg_context_tokens", refreshed["thresholds"]["by_provider"]["claude-code"])

        cur = snapshot(START + 8 * DAY, days=1, count=60, context=20_000, provider="claude-code")
        cur["by_provider"]["claude-code"][COLD_P50] = 20_000
        sess = Session("sess_pace", "proj_pace", first_seen_ts=START + 8 * DAY)
        for n in range(60):
            sess.turns.append(TurnMetric(START + 8 * DAY + n, "claude-sonnet-5-5", 20_000, 0, 0, 200))
        sess.tools.append(ToolMetric(START + 8 * DAY + 1, "Bash", 5.0, "bash_parser_block", block_reason="shell_syntax_block"))
        cur = build_snapshot(CollectedData({("claude-code", "sess_pace"): sess}, {"claude-code": Coverage([], status="observed")}),
                             "24h", START + 8 * DAY, START + 9 * DAY, ["claude-code"])
        cur_cons = evaluate_consumption(cur, refreshed)
        findings = {f.id: f for f in diagnose_snapshot(cur, thresholds=refreshed, consumption=cur_cons)}
        pace = findings["usage-pace"]
        self.assertFalse(any("block_reason" in item for item in pace.culprits))
        self.assertEqual(pace.verify.metric, "daily_tokens")
        self.assertEqual(pace.verify.command, "harness-doctor doctor --window 7d --providers claude-code")


class SuggestionTests(unittest.TestCase):
    def scan(self, *, hours, unused, hooks, over):
        return {
            "coverage_status": "observed",
            "window": {"duration_hours": hours},
            "cold_start_inventory": {"by_provider": {"claude-code": {
                "mcp": {"usage": {"status": "no_calls_observed", "count": unused}},
                "hooks": {"status": "known", "count": hooks},
                "rules": {"lines_over_budget": over},
            }}},
        }

    def test_short_window_hides_unused_mcp_and_keeps_config_cuts(self):
        short = suggest_cuts(self.scan(hours=24, unused=3, hooks=4, over=12))
        self.assertEqual([item["id"] for item in short], ["hook-dispatcher", "rules-index"])
        hook, rules = short
        self.assertNotIn("PreToolUse", hook["action"])
        self.assertNotIn("has no hook", hook["action"])
        self.assertIn("one event and one matcher", hook["action"])
        self.assertIn("Verify that Read is unhooked", hook["action"])
        self.assertIn("settings.json", hook["path"])
        self.assertNotIn("every turn", rules["action"])
        self.assertIn("rarely needed notes", rules["action"])
        week = suggest_cuts(self.scan(hours=168, unused=1, hooks=3, over=0))
        self.assertEqual([item["id"] for item in week], ["unused-mcp"])
        self.assertIn("no attributed calls", week[0]["evidence"])
        self.assertIn("plugins", week[0]["path"])
        self.assertIn(".mcp.json", week[0]["path"])
        self.assertNotIn("http", json.dumps(week))
        quiet = suggest_cuts(self.scan(hours=168, unused=0, hooks=3, over=0))
        self.assertEqual(quiet, [])

    def stop_scan(self, *, hours, stop_blocks, pre_tool_denials=0, runs=120, duration=None):
        session = Session("stop", "proj", hooks=[
            HookMetric(START + n, "SubagentStop" if n % 2 else "Stop", "Stop", duration, n < stop_blocks)
            for n in range(runs)
        ] + [HookMetric(START + runs + n, "PreToolUse", "PreToolUse", 3, True) for n in range(pre_tool_denials)])
        data = CollectedData({("claude-code", "stop"): session}, {"claude-code": Coverage(["/x"], status="observed")})
        report = build_snapshot(data, f"{hours}h", START, START + hours * 3600, ["claude-code"])
        report["cold_start_inventory"] = {"by_provider": {"claude-code": {"hooks": {"status": "known", "count": 1}}}}
        return report

    def test_quiet_stop_hook_counts_only_stop_blocks(self):
        report = self.stop_scan(hours=168, stop_blocks=0, pre_tool_denials=5)
        row = report["by_provider"]["claude-code"]
        self.assertEqual((row["stop_hook_runs"], row["stop_hook_denials"], row["hook_denials"]), (120, 0, 5))
        self.assertEqual(row["stop_hook_duration_ms_sum"], 0.0)
        cuts = suggest_cuts(report)
        self.assertEqual([item["id"] for item in cuts], ["quiet-stop-hook"])
        self.assertEqual(cuts[0]["evidence"], "120 Stop hook runs had 0 blocking decisions in this window.")
        self.assertEqual((cuts[0]["metric"], cuts[0]["path"]), ("hook_latency_p50_ms", PATHS["claude-code"]["hooks"]))
        self.assertIn("injects context or logs output", cuts[0]["action"])
        self.assertNotIn("unused", cuts[0]["action"])

    def test_quiet_stop_hook_requires_observed_claude_coverage(self):
        report = self.stop_scan(hours=168, stop_blocks=0)
        report["coverage_status"] = "partial_coverage"
        report["coverage"]["codex"] = {"status": "no_sources"}
        cut, = suggest_cuts(report)
        self.assertEqual(cut["id"], "quiet-stop-hook")
        self.assertIn("safety", cut["action"])
        self.assertIn("approval", cut["action"])
        report["cold_start_inventory"]["by_provider"]["claude-code"]["rules"] = {"lines_over_budget": 2}
        for status in ("partial_coverage", "parse_failure", "empty_window", "no_sources"):
            with self.subTest(status=status):
                report["coverage"]["claude-code"]["status"] = status
                self.assertEqual([item["id"] for item in suggest_cuts(report)], ["rules-index"])

    def test_quiet_stop_hook_needs_zero_blocks_a_week_and_current_fields(self):
        self.assertEqual(suggest_cuts(self.stop_scan(hours=168, stop_blocks=1)), [])
        self.assertEqual(suggest_cuts(self.stop_scan(hours=24, stop_blocks=0, runs=200)), [])
        self.assertEqual(suggest_cuts(self.stop_scan(hours=168, stop_blocks=0, runs=99)), [])
        legacy = self.stop_scan(hours=168, stop_blocks=0)
        del legacy["by_provider"]["claude-code"]["stop_hook_denials"]
        self.assertEqual(suggest_cuts(legacy), [])

    def test_quiet_stop_hook_reports_total_duration_in_seconds(self):
        cuts = suggest_cuts(self.stop_scan(hours=168, stop_blocks=0, runs=1_200, duration=12.5))
        self.assertEqual(cuts[0]["evidence"],
                         "1,200 Stop hook runs had 0 blocking decisions in this window (15.0s total recorded duration).")

    def test_compact_json_and_html_include_the_same_cuts(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        env = patch.dict(os.environ, {
            "HOME": home.name, "USERPROFILE": home.name, "CODEX_HOME": home.name,
            "CLAUDE_CONFIG_DIR": home.name, "HARNESS_DOCTOR_HOME": home.name,
        })
        env.start()
        self.addCleanup(env.stop)
        report = snapshot(START, days=7)
        report["recovery"] = ""
        report["window"]["duration_hours"] = 168
        report["cold_start_inventory"] = {"scope": "user-level only", "shared_skills": {}, "by_provider": {
            "codex": {
                "mcp": {"status": "known", "count": 2, "usage": {"status": "no_calls_observed", "count": 2},
                        "observed_in_window": {"status": "known", "count": 0}},
                "hooks": {"status": "known", "count": 4},
                "rules": {"status": "known", "count": 1, "lines": 109, "tokens_estimate": 1,
                          "lines_over_budget": 9},
                "skills": {"status": "known", "count": 0},
            },
        }}
        body = json.loads(compact_json(report, [], []))
        self.assertEqual(
            [item["id"] for item in body["suggestions"]],
            ["unused-mcp", "hook-dispatcher", "rules-index"],
        )
        self.assertIn("config.toml", body["suggestions"][1]["path"])
        html = render_doctor_html(report, [], [])
        self.assertIn("Suggested cuts", html)
        self.assertIn("unused-mcp", html)
        self.assertIn("unhooked", html)
        self.assertNotIn("PreToolUse", html)
        self.assertNotIn("<script", html.lower())

    def test_budget_pressure_omits_suggestions_and_keeps_finding_detail(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        env = patch.dict(os.environ, {
            "HOME": home.name, "USERPROFILE": home.name, "CODEX_HOME": home.name,
            "CLAUDE_CONFIG_DIR": home.name, "HARNESS_DOCTOR_HOME": home.name,
        })
        env.start()
        self.addCleanup(env.stop)
        report = snapshot(START, days=7)
        report["recovery"] = ""
        report["window"]["duration_hours"] = 168
        provider = {
            "mcp": {"status": "known", "count": 2, "usage": {"status": "no_calls_observed", "count": 2},
                    "observed_in_window": {"status": "known", "count": 0}},
            "hooks": {"status": "known", "count": 4},
            "rules": {"status": "known", "count": 1, "lines": 109, "tokens_estimate": 1,
                      "lines_over_budget": 9},
            "skills": {"status": "known", "count": 0},
        }
        report["cold_start_inventory"] = {
            "scope": "user-level only", "shared_skills": {}, "by_provider": {"codex": provider},
        }
        finding = Finding(
            id="fixture-detail", severity="low", provider="codex", title="Fixture detail stays",
            observed=1.0, threshold=2.0, unit="tokens", denominator=1, culprits=[],
            levers=[Lever("Keep the step", True, "logical/path", ["keep-this-step"])],
            deletion_safety_check=None,
            verify=Verify("avg_context_tokens", "harness-doctor doctor --window 7d", None),
            evidence_note="keep-this-evidence-note",
        )
        low, high, chosen = 0, 12_000, None
        while low <= high:
            provider["review_note"] = "n" * ((low + high) // 2)
            try:
                body = json.loads(compact_json(report, [finding], []))
            except ValueError:
                high = (low + high) // 2 - 1
                continue
            omitted = body.get("omitted", [])
            detail = body.get("findings") or [{}]
            kept = (
                "suggestions" in omitted and "suggestions" not in body
                and "findings.prose" not in omitted
                and detail[0].get("evidence_note") == "keep-this-evidence-note"
                and detail[0].get("levers", [{}])[0].get("steps") == ["keep-this-step"]
            )
            if kept:
                chosen = body
                break
            if "suggestions" in body:
                low = (low + high) // 2 + 1
            else:
                high = (low + high) // 2 - 1
        self.assertIsNotNone(chosen)
        self.assertIn("suggestions", chosen["omitted"])
        self.assertEqual(chosen["findings"][0]["evidence_note"], "keep-this-evidence-note")
        self.assertEqual(chosen["findings"][0]["levers"][0]["steps"], ["keep-this-step"])

    def test_full_json_prints_suggestions_the_snapshot_omits(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        root = Path(home.name)
        codex = root / "codex"
        (codex / "sessions").mkdir(parents=True)
        (codex / "config.toml").write_text(
            '[mcp_servers."private-mcp-canary"]\n'
            + "".join(f"[[hooks.Event{index}.hooks]]\n" for index in range(4)),
            encoding="utf-8",
        )
        (codex / "sessions" / "test.jsonl").write_text(
            json.dumps({"type": "token_usage_record", "timestamp": START,
                        "payload": {"usage": {"input_tokens": 3000}}}) + "\n",
            encoding="utf-8",
        )
        env = patch.dict(os.environ, {
            "HOME": home.name, "USERPROFILE": home.name, "CODEX_HOME": str(codex),
            "CLAUDE_CONFIG_DIR": str(root / "claude"), "HARNESS_DOCTOR_HOME": str(root / "state"),
        })
        env.start()
        self.addCleanup(env.stop)
        until = datetime.fromtimestamp(START + 3600, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["doctor", "--providers", "codex", "--window", "24h", "--until", until,
                         "--json", "--full"])
        self.assertEqual((code, err.getvalue()), (0, ""))
        report = json.loads(out.getvalue())
        self.assertEqual(report["schema_version"], "0.3")
        self.assertEqual([item["id"] for item in report["suggestions"]], ["hook-dispatcher"])
        self.assertIn("config.toml", report["suggestions"][0]["path"])
        self.assertNotIn("private-mcp-canary", out.getvalue())
        saved = root / "snapshot.json"
        save_out, save_err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(save_out), contextlib.redirect_stderr(save_err):
            save_code = main(["doctor", "--providers", "codex", "--window", "24h", "--until", until,
                              "--json", "--save", str(saved)])
        self.assertEqual((save_code, save_err.getvalue()), (0, ""))
        self.assertNotIn("suggestions", json.loads(saved.read_text(encoding="utf-8")))

    def test_unused_skills_and_long_thread_suggestions(self):
        short_scan = {
            "coverage_status": "observed",
            "window": {"duration_hours": 24},
            "by_provider": {"claude-code": {"transcript_max_session_mb": 199.9}},
            "cold_start_inventory": {"by_provider": {"claude-code": {
                "mcp": {"usage": {"status": "no_calls_observed", "count": 0}},
                "skills": {"usage": {"status": "no_calls_observed", "count": 25}},
                "plugin_skills": {"usage": {"status": "no_calls_observed", "count": 10}},
                "hooks": {"status": "known", "count": 2},
                "rules": {"lines_over_budget": 0},
            }}},
        }
        self.assertEqual(suggest_cuts(short_scan), [])

        observed_bloat = {
            "coverage_status": "observed",
            "window": {"duration_hours": 24},
            "by_provider": {"claude-code": {"transcript_max_session_mb": 240.5}},
            "cold_start_inventory": {"by_provider": {"claude-code": {
                "mcp": {"usage": {"status": "no_calls_observed", "count": 0}},
                "observed_startup": {
                    "p50_initial_skill_count": 293.0,
                    "p50_initial_skill_tokens_estimate": 7497.0,
                },
                "hooks": {"status": "known", "count": 2},
                "rules": {"lines_over_budget": 0},
            }}},
        }
        cuts = suggest_cuts(observed_bloat)
        self.assertEqual([item["id"] for item in cuts], ["unused-skills", "long-thread"])
        self.assertIn("293 skills", cuts[0]["evidence"])
        self.assertIn("commands", cuts[0]["path"])
        self.assertIn("autoCompactWindow", cuts[1]["action"])
        self.assertIn("240.5 MB", cuts[1]["evidence"])

        self.assertIn("~/.claude/skills", cuts[0]["path"])
        self.assertIn("Largest active session transcripts total 240.5 MB", cuts[1]["evidence"])

        # Only Claude Code attributes skill calls, so static unused-skill counts are known only there.
        week_skills = {
            "coverage_status": "observed",
            "window": {"duration_hours": 168},
            "by_provider": {"claude-code": {"transcript_max_session_mb": 12.0},
                            "codex": {"transcript_max_session_mb": 215.0}},
            "cold_start_inventory": {"by_provider": {
                "claude-code": {
                    "mcp": {"usage": {"status": "no_calls_observed", "count": 0}},
                    "skills": {"usage": {"status": "no_calls_observed", "count": 8}},
                    "plugin_skills": {"usage": {"status": "no_calls_observed", "count": 4}},
                    "hooks": {"status": "known", "count": 1},
                    "rules": {"lines_over_budget": 0},
                },
                "codex": {
                    "mcp": {"usage": {"status": "no_calls_observed", "count": 0}},
                    "skills": {"usage": {"status": "unknown", "count": None}},
                    "hooks": {"status": "known", "count": 1},
                    "rules": {"lines_over_budget": 0},
                },
            }},
        }
        week_cuts = suggest_cuts(week_skills)
        self.assertEqual([(item["id"], item["provider"]) for item in week_cuts],
                         [("unused-skills", "claude-code"), ("long-thread", "codex")])
        self.assertIn("12 configured skills", week_cuts[0]["evidence"])
        self.assertNotIn("autoCompactWindow", week_cuts[1]["action"])

    def _skill_inventory(self, root, hooks):
        claude = root / "claude"
        skill = claude / "skills" / "folder-name"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("---\nname: 'pretty-name'  # comment\ndescription: d\n---\nbody\n",
                                        encoding="utf-8")
        (claude / "settings.json").write_text(json.dumps({"hooks": hooks}), encoding="utf-8")
        salt = "16-character-minimum"
        env = patch.dict(os.environ, {"HOME": str(root), "USERPROFILE": str(root), "CLAUDE_CONFIG_DIR": str(claude)})
        env.start()
        self.addCleanup(env.stop)

        def scan(invoked):
            from harness_doctor.models import UsageMetric
            from harness_doctor.privacy import pseudonymize
            session = Session("sess_a", "proj_a", first_seen_ts=START)
            session.usage.append(UsageMetric(START, pseudonymize("skill", invoked, salt, 12)))
            data = CollectedData({("claude-code", "sess_a"): session},
                                 {"claude-code": Coverage(["/logs/a.jsonl"], files_scanned=1, status="observed")})
            return cold_start_inventory(["claude-code"], 100, data, salt)["by_provider"]["claude-code"]
        return scan

    def test_frontmatter_name_counts_as_a_skill_call(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        scan = self._skill_inventory(Path(temp.name), {})
        for invoked in ("pretty-name", "folder-name"):
            with self.subTest(invoked=invoked):
                self.assertEqual(scan(invoked)["skills"]["usage"], {"status": "no_calls_observed", "count": 0})
        self.assertEqual(scan("other-skill")["skills"]["usage"], {"status": "no_calls_observed", "count": 1})

    def test_prompt_type_hooks_do_not_count_toward_the_dispatcher(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        prompt = {"type": "prompt", "prompt": "Check the result."}
        command = {"type": "command", "command": "true"}
        hooks = {"Stop": [{"hooks": [prompt, prompt, prompt]}],
                 "PreToolUse": [{"matcher": "Bash", "hooks": [command, prompt, {"command": "true"}]}]}
        inventory = self._skill_inventory(Path(temp.name), hooks)("folder-name")
        self.assertEqual(inventory["hooks"], {"status": "known", "count": 2})
        report = {"coverage_status": "observed", "window": {"duration_hours": 168},
                  "cold_start_inventory": {"by_provider": {"claude-code": inventory}}}
        self.assertNotIn("hook-dispatcher", [item["id"] for item in suggest_cuts(report)])

    def test_avg_context_lever_names_claude_settings_only_for_claude_code(self):
        for provider in ("claude-code", "codex", "antigravity"):
            with self.subTest(provider=provider):
                report = snapshot(START, days=7, context=400_000, provider=provider)
                report["cold_start_inventory"] = {"by_provider": {}}
                finding = next(item for item in diagnose_snapshot(report) if item.id == "avg-context")
                text = json.dumps(finding.as_dict())
                if provider == "claude-code":
                    self.assertIn("autoCompactWindow", text)
                    self.assertIn("settings.json", finding.levers[0].target_config_logical_path)
                else:
                    self.assertNotIn("autoCompactWindow", text)
                    self.assertNotIn("settings.json", text)
                    self.assertNotIn("Claude", text)

    def test_budget_pressure_trims_suggestions_one_at_a_time(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        env = patch.dict(os.environ, {
            "HOME": home.name, "USERPROFILE": home.name, "CODEX_HOME": home.name,
            "CLAUDE_CONFIG_DIR": home.name, "HARNESS_DOCTOR_HOME": home.name,
        })
        env.start()
        self.addCleanup(env.stop)
        report = snapshot(START, days=7)
        report["recovery"] = ""
        report["window"]["duration_hours"] = 168
        provider = {
            "mcp": {"status": "known", "count": 2, "usage": {"status": "no_calls_observed", "count": 2},
                    "observed_in_window": {"status": "known", "count": 0}},
            "hooks": {"status": "known", "count": 4},
            "rules": {"status": "known", "count": 1, "lines": 109, "tokens_estimate": 1, "lines_over_budget": 9},
            "skills": {"status": "known", "count": 0},
        }
        report["cold_start_inventory"] = {"scope": "user-level only", "shared_skills": {}, "by_provider": {"codex": provider}}
        seen = {}
        for pad in range(0, 9_000, 25):
            provider["review_note"] = "n" * pad
            try:
                body = json.loads(compact_json(report, [], []))
            except ValueError:
                break
            ids = tuple(item["id"] for item in body.get("suggestions", []))
            safety = all("safety" in item for item in body.get("suggestions", []))
            seen.setdefault((ids, safety), body.get("omitted", []))
        full = ("unused-mcp", "hook-dispatcher", "rules-index")
        self.assertIn((full, True), seen)
        self.assertIn((full, False), seen)
        self.assertIn(("unused-mcp", "hook-dispatcher"), [ids for ids, _ in seen])
        self.assertIn(("unused-mcp",), [ids for ids, _ in seen])
        self.assertIn(((), True), seen)
        self.assertIn("suggestions.safety", seen[full, False])
        self.assertNotIn("suggestions", seen[full, False])
        self.assertIn("suggestions", seen[("unused-mcp",), False])


class HtmlHealthTests(unittest.TestCase):
    def test_empty_findings_pill_follows_coverage(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        env = patch.dict(os.environ, {"HOME": home.name, "USERPROFILE": home.name, "CODEX_HOME": home.name,
                                      "CLAUDE_CONFIG_DIR": home.name, "HARNESS_DOCTOR_HOME": home.name})
        env.start()
        self.addCleanup(env.stop)
        cases = (("observed", "", "HEALTHY"), ("partial_coverage", "", "PARTIAL COVERAGE"),
                 ("no_sources", "Check the logical roots.", "NO_DATA"))
        for status, recovery, label in cases:
            with self.subTest(status=status):
                report = snapshot(START, days=1)
                report["coverage_status"] = status
                report["recovery"] = recovery
                report["cold_start_inventory"] = {"scope": "user-level only", "shared_skills": {}, "by_provider": {}}
                html = render_doctor_html(report, [], [])
                section = html[html.index("<h2>Top findings</h2>"):]
                section = section[:section.index("</section>")]
                self.assertIn(f">{label}</span>", section)
                if label != "HEALTHY":
                    self.assertNotIn("HEALTHY", section)
                    self.assertNotIn("pill-good", section)
