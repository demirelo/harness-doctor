"""Offline commands for local coding-agent logs."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from dataclasses import replace
from datetime import date, datetime, timezone
from pathlib import Path

from . import SCHEMA_VERSION, __version__, repeats
from .adapters import ALL_PROVIDER_NAMES, get_adapters
from .adapters.base import Window, remote_path
from .delta import METRICS, compute_delta, load_snapshot
from .findings import Finding, compact_json, diagnose_snapshot, top_threads
from .metrics import build_snapshot, rank_sessions, scan_coverage, utc, window_info
from .models import CollectedData
from .privacy import (
    LocalLabels, SaltError, SnapshotTargetError, run_salt, write_html_report, write_snapshot, write_thresholds,
)
from .suggestions import suggest_cuts
from .thresholds import (
    COLD_P50,
    CONSUMPTION_SIGNALS,
    apply_overrides,
    calibrate_profile,
    default_thresholds_path,
    evaluate_consumption,
    load_thresholds,
    parse_override,
)


SORTS = {
    "context": "avg_context_tokens", "max_context": "max_context_tokens",
    "context_share": "max_context_share", "cache": "cache_read_per_tool",
    "friction": "friction_rate", "errors": "tool_errors", "disk": "transcript_bytes", "turns": "turns",
}
RECOVERY = {
    "no_sources": "Check the logical roots and run a supported agent with transcript logging enabled.",
    "empty_window": "Choose a wider window or an end time that includes a recorded turn or completed tool call.",
    "parse_failure": "Check file permissions and JSONL timestamps in the logical roots.",
}
RATE_FIELDS = {metric.name for metric in METRICS if metric.kind == "rate"}


class UsageError(Exception):
    pass


class Parser(argparse.ArgumentParser):
    json_help = False

    def error(self, message):
        # argparse can include arbitrary paths and argument values in error text.
        raise UsageError("Invalid arguments. Run harness-doctor --help for usage.")

    def print_help(self, file=None):
        if self.json_help:
            print(json.dumps({"help": self.format_help()}), file=file)
        else:
            super().print_help(file)


def _parser(json_requested: bool) -> Parser:
    parser = Parser(prog="harness-doctor", description="Measure local coding-agent sessions offline.",
                    allow_abbrev=False)
    parser.json_help = json_requested
    parser.add_argument("--version", "-V", action="store_true", help="Show the release version")
    commands = parser.add_subparsers(dest="command", required=False)
    doctor = commands.add_parser("doctor", help="Report coverage, friction, and cold-start inventory", allow_abbrev=False)
    doctor.add_argument("--save", nargs="?", const=True, metavar="PATH", help="Save a private JSON snapshot")
    doctor.add_argument("--errors", action="store_true", help="Expand error and friction attribution")
    doctor.add_argument("--full", action="store_true", help="With --json, print the full snapshot")
    doctor.add_argument("--max-rule-lines", type=int, default=100, metavar="N")
    doctor.add_argument("--thresholds", metavar="PATH", help="Path to thresholds and baseline JSON file")
    doctor.add_argument("--calibrate", action="store_true",
                        help="Save personal baseline rates and guardrail thresholds")
    doctor.add_argument("--set", action="append", metavar="SPEC",
                        help="Set threshold ([provider.]metric=value[:target|guardrail]|off)")
    sessions = commands.add_parser("sessions", help="Rank active local sessions", allow_abbrev=False)
    sessions.add_argument("--sort", default="context", help=f"Sort keys: {', '.join(SORTS)}")
    sessions.add_argument("--limit", type=int, default=15)
    repeat = commands.add_parser("repeats", help="Find repeated commands and scripts within each project",
                                 allow_abbrev=False)
    repeat.add_argument("--project", metavar="PATH", help="Match an exact recorded working directory")
    repeat.add_argument("--search", metavar="TEXT", help="Match a literal substring in command or code inputs")
    repeat.add_argument("--by", choices=("input", "family"), default="input", help="Group exact inputs or broad families")
    repeat.add_argument("--min-sessions", type=int, default=2, help="Minimum distinct sessions per group (default 2)")
    repeat.add_argument("--limit", type=int, default=10, help="Maximum groups to show (default 10)")
    repeat.add_argument("--reveal", action="store_true", help="Show project and transcript paths with call/result lines")
    delta = commands.add_parser("delta", help="Compare snapshots or adjacent date windows", allow_abbrev=False)
    delta.add_argument("snapshots", nargs="*", metavar="SNAPSHOT")
    delta.add_argument("--at", metavar="YYYY-MM-DD", help="UTC date separating before and after")
    delta.add_argument("--days", type=int, metavar="N", help="Days per side for --at (default 7)")
    delta.add_argument("--metric", choices=[m.name for m in METRICS], help="Designate a primary metric")
    for command in (doctor, delta):
        command.add_argument("--html", metavar="PATH", help="Save a private self-contained HTML report")
    for command in (doctor, sessions, delta, repeat):
        command.json_help = json_requested
        choices = repeats.PROVIDERS if command is repeat else ALL_PROVIDER_NAMES
        command.add_argument("--providers", action="append", metavar="NAME[,NAME]",
                             help="Select from " + ", ".join(choices))
        command.add_argument("--json", action="store_true", help="Output JSON")
    for command in (doctor, sessions, repeat):
        command.add_argument("--window", default="7d" if command is repeat else "24h",
                             help="Window length in minutes, hours, days, or weeks (default %(default)s)")
        command.add_argument("--until", metavar="ISO_DATE_OR_TIME", help="Exclusive end, in local time if no offset")
    for command in (doctor, sessions):
        privacy = command.add_mutually_exclusive_group()
        privacy.add_argument("--reveal", action="store_true", help="Show local project, transcript, MCP, and skill labels")
        privacy.add_argument("--redact", action="store_true", help="Redact private labels even in a terminal")
    return parser


def _providers(values: list[str] | None) -> list[str]:
    if values is None:
        return list(ALL_PROVIDER_NAMES)
    selected = list(dict.fromkeys(name.strip().lower() for value in values for name in value.split(",")))
    if any(name not in ALL_PROVIDER_NAMES for name in selected):
        raise UsageError("Choose providers from claude-code, codex, antigravity.")
    return selected


def _bounds(label: str, until: str | None) -> tuple[float, float]:
    match = re.fullmatch(r"([1-9][0-9]{0,5})([mhdw])", label)
    if match is None:
        raise UsageError("Use a positive window such as 24h, 4d, or 30m.")
    length = int(match[1]) * {"m": 60, "h": 3600, "d": 86400, "w": 604800}[match[2]]
    try:
        if until:
            value = until[:-1] + "+00:00" if until.endswith("Z") else until
            end = datetime.fromisoformat(value).timestamp()
        else:
            end = time.time()
        start = end - length
        datetime.fromtimestamp(start, timezone.utc)
    except (ValueError, OverflowError, OSError):
        raise UsageError("Use a valid ISO date or datetime and a supported window.") from None
    return start, end


def _collect(providers: list[str], salt: str, *windows: Window, labels: LocalLabels | None = None,
             action_reader: repeats.ActionReader | None = None) -> list[CollectedData]:
    results = [CollectedData() for _ in windows]
    for adapter in get_adapters(providers, salt, labels):
        adapter.action_reader = action_reader
        for data, part in zip(results, adapter.collect_windows(*windows)):
            data.sessions.update(part.sessions)
            data.coverage.update(part.coverage)
    return results


ANSI = {"bold": "1", "dim": "2", "red": "31", "green": "32", "yellow": "33", "cyan": "36"}


def _use_color() -> bool:
    return sys.stdout.isatty() and not os.environ.get("NO_COLOR") and os.environ.get("TERM") != "dumb"


def _paint(text: str, *styles: str, color: bool) -> str:
    if not color or not styles:
        return text
    return f"\033[{';'.join(ANSI[style] for style in styles)}m{text}\033[0m"


def _rule(width: int) -> str:
    encoding = sys.stdout.encoding or "utf-8"
    try:
        "─".encode(encoding)
        char = "─"
    except (LookupError, UnicodeEncodeError):
        char = "-"
    return char * width


def _status_style(status: str) -> tuple[str, ...]:
    if status in ("observed", "improved"):
        return ("bold", "green")
    if status in ("partial_coverage", "not_comparable"):
        return ("bold", "yellow")
    if status in ("regressed", "no_sources", "empty_window", "parse_failure"):
        return ("bold", "red")
    if status == "moved":
        return ("bold", "cyan")
    return ("dim",)


def _coverage_text(report: dict, *, color: bool = False) -> None:
    window = report["window"]
    print(_paint(f"UTC window [{window['since_utc']}, {window['until_utc']})", "dim", color=color))
    status = report["coverage_status"]
    print(f"Coverage {_paint(status, *_status_style(status), color=color)}")
    if report.get("recovery"):
        print(report["recovery"])
    for provider, stats in report["coverage"].items():
        name = "antigravity (transcript.jsonl)" if provider == "antigravity" else provider
        roots = ", ".join(stats["roots_logical"])
        existing = ", ".join(stats["roots_existing"]) or "none"
        print(f"  {name}  {stats['status']}  {stats['files_scanned']}/{stats['files_matched']} files scanned"
              f"  {stats['files_skipped_stale']} stale"
              f"  {stats['unreadable_files']} unreadable  {stats['parse_warnings']} parse warnings"
              f"  {stats['invalid_timestamps']} invalid timestamps")
        if status != "observed":
            print(f"    Roots {roots}  |  Present {existing}")
    if status == "partial_coverage":
        print(_paint("Warning: coverage is partial. Interpret counts using the provider status above.", "yellow", color=color))


def _format(value, metric: str = "") -> str:
    if value is None:
        return "n/a"
    if metric in RATE_FIELDS:
        return f"{value:.2%}"
    if metric.endswith(("_tokens", "_per_tool", "_per_day")):
        return f"{round(value):,}"
    if isinstance(value, float):
        return f"{value:,.0f}" if value.is_integer() else f"{value:,.2f}"
    return f"{value:,}"


def _inventory_count(item: dict, *, max_names: int = 6) -> str:
    count = _format(item["count"]) if item["status"] == "known" else "unknown"
    detail = []
    if "description_tokens_estimate" in item:
        detail.append(f"description tokens ~{_format(item['description_tokens_estimate'])}")
        if item.get("avg_description_tokens_estimate") is not None:
            detail.append(f"~{_format(item['avg_description_tokens_estimate'])} tokens/skill")
    if (usage := item.get("usage")) and usage["status"] != "short_window":
        detail.append("usage unknown" if usage["status"] == "unknown" else
                      f"{_format(usage['count'])} with no calls observed")
    if names := item.get("names"):
        shown = names[:max_names]
        extra = len(names) - len(shown)
        names_txt = ", ".join(shown) + (f", +{extra} more" if extra > 0 else "")
        detail.append(names_txt)
    return f"{count} ({', '.join(detail)})" if detail else count


def _doctor_text(
    report: dict,
    findings: list[Finding],
    threads: list[dict],
    expanded: bool,
    saved: bool,
    html_saved: bool = False,
    *,
    consumption: dict | None = None,
    thresholds_saved: bool = False,
    cal_notes: list[str] | None = None,
) -> None:
    color = _use_color()
    stale = sum(row["files_skipped_stale"] for row in report["coverage"].values())
    observed = sum(row["status"] in ("observed", "partial_coverage") for row in report["coverage"].values())
    sessions = report["overall"]["sessions"]
    status = report["coverage_status"]
    banner = _paint(f"HARNESS DOCTOR {__version__}", "bold", "cyan", color=color)
    status_txt = _paint(status, *_status_style(status), color=color)
    print(f"{banner}  ·  {report['window']['label']}"
          f"  ·  {sessions:,} {'thread' if sessions == 1 else 'threads'}"
          f"  ·  {observed} {'provider' if observed == 1 else 'providers'}"
          f"  ·  Coverage: {status_txt}  ·  {stale:,} stale files skipped")
    if status != "observed":
        _coverage_text(report, color=color)
    table_head = (
        f"{'Provider':<14} {'Threads':>7} {'Completed':>10} {'Friction':>9} "
        f"{'Agent/Env':>10} {'AvgCtx':>10} {'MainCold':>9} {'ColdP50':>10} {'CacheR/Tool':>12}"
    )
    print(_paint(table_head, "bold", color=color))
    print(_paint(_rule(len(table_head)), "dim", color=color))
    for provider, row in (*report["by_provider"].items(), ("Overall", report["overall"])):
        line = (f"{provider:<14} {row['sessions']:>7,} {row['completed_tool_calls']:>10,} "
                f"{_format(row['friction_rate'], 'friction_rate'):>9} "
                f"{_format(row['agent_or_env_rate'], 'agent_or_env_rate'):>10} "
                f"{_format(row['avg_context_tokens'], 'avg_context_tokens'):>10} {row['main_cold_start_count']:>9,} "
                f"{_format(row[COLD_P50], COLD_P50):>10} "
                f"{_format(row['cache_read_per_tool'], 'cache_read_per_tool'):>12}")
        print(_paint(line, "bold", color=color) if provider == "Overall" else line)
    for provider, groups in report["cold_start_breakdown"].items():
        for key in ("model", "project"):
            if entries := groups[f"by_{key}"]:
                pairs = ", ".join(f"{row[key]} ({row['count']}, p50 {_format(row['p50_context_tokens'], COLD_P50)}, "
                                  f"mean {_format(row['avg_context_tokens'], COLD_P50)})" for row in entries)
                print(f"  {provider} cold starts by {key} · {pairs}")
    cons_block = consumption or report.get("consumption_analysis") or evaluate_consumption(report, None)
    active_cons = [(p, crow) for p, crow in cons_block["by_provider"].items()
                   if report["by_provider"][p].get("turns") or crow.get("quota")]
    if active_cons:
        state_lbl = (
            "stale thresholds · rerun --window 7d --calibrate" if cons_block.get("stale_profile")
            else "calibrated baseline" if cons_block["calibrated"]
            else "uncalibrated · run --window 7d --calibrate"
        )
        print(f"\n{_paint('Subscription & consumption', 'bold', 'cyan', color=color)} ({state_lbl})")
        if cons_block.get("stale_profile"):
            print(_paint(
                "  Warning: saved thresholds use an older metric definition version; calibrated baselines/guardrails "
                "were ignored until you rerun --window 7d --calibrate.",
                "yellow",
                color=color,
            ))
        for provider, crow in active_cons:
            nc = _format(crow.get("non_cache_tokens_per_day"), "_per_day")
            tot = _format(crow.get("tokens_per_day"), "_per_day")
            parts = [f"{nc} non-cache tokens/active day", f"{tot} total tokens/active day"]
            for key, label in (("non_cache_vs_baseline", "non-cache tokens"), ("total_vs_baseline", "total tokens"),
                               ("volume_vs_baseline", "activity")):
                if crow.get(key) is not None:
                    parts.append(f"{crow[key]:.2f}x {label} baseline")
            if quota := crow.get("quota"):
                for slot in quota["slots"].values():
                    q_txt = f"{slot['used_percent']:.1f}% of {slot['window_hours']:g}h quota"
                    if slot.get("pace_ratio") is not None:
                        q_txt += f" ({slot['pace_ratio']:.2f}x pace)"
                    parts.append(q_txt)
            st_lbl = crow["status"]
            if signal := CONSUMPTION_SIGNALS.get(crow.get("root_cause")):
                parts.append(signal)
            st_style = ("red",) if crow["status"] == "budget_exceeded" else ("yellow",) if crow["status"] == "fast" else ("green",)
            print(f"  {provider:<13}  {' · '.join(parts)} · {_paint(st_lbl, *st_style, color=color)}")
    if findings:
        print(f"\n{_paint('Top findings', 'bold', 'cyan', color=color)}")
    for finding in findings:
        severity = {"high": "HIGH", "medium": "MED", "low": "LOW"}[finding.severity]
        sev_style = {"high": ("bold", "red"), "medium": ("bold", "yellow"), "low": ("bold", "green")}[finding.severity]
        display_field = ("friction_rate" if finding.unit == "rate"
                         else "_tokens" if finding.unit in ("tokens", "tokens/tool", "tokens/day") else "")
        unit = "" if finding.unit == "rate" else f" {finding.unit}"
        observed, threshold = (_format(value, display_field) for value in (finding.observed, finding.threshold))
        badge = _paint(f"[{severity}]", *sev_style, color=color)
        title = _paint(finding.title, "bold", color=color)
        src_tag = f" [{finding.threshold_intent}]" if finding.threshold_source != "default" else ""
        print(f"  {badge} {title} · {finding.provider} · {observed} vs {threshold}{unit}"
              f" ({finding.denominator:,} {'observation' if finding.denominator == 1 else 'observations'}){src_tag}")
        for culprit in finding.culprits:
            details = ", ".join(
                f"{key.replace('_', ' ')} {_format(value)}{'%' if value is not None and '_pct' in key else ''}"
                if value is None or isinstance(value, (int, float))
                else CONSUMPTION_SIGNALS.get(value, value) if key == "root_cause" else f"{key} {value}"
                for key, value in culprit.items()
            )
            print(f"    {_paint('Measured:', 'dim', color=color)} {details}")
        for lever in finding.levers:
            print(f"    {_paint('Action:', 'cyan', color=color)} {lever.action} · {lever.target_config_logical_path}"
                  f" · {' '.join(lever.steps)}")
        print(f"    {_paint('Note:', 'dim', color=color)} {finding.evidence_note}")
        if finding.deletion_safety_check:
            print(f"    {_paint('Safety:', 'yellow', color=color)} {finding.deletion_safety_check}")
        when = f"  ·  Earliest UTC date {finding.verify.earliest_date}" if finding.verify.earliest_date else ""
        print(f"    {_paint('Verify:', 'dim', color=color)} {finding.verify.command}{when}")
    suggestions = suggest_cuts(report)
    if suggestions:
        print(f"\n{_paint('Suggested cuts', 'bold', 'cyan', color=color)}")
        for item in suggestions:
            print(f"  {item['provider']:<13}  {item['id']}  {item['evidence']}")
            print(f"    {_paint('Action:', 'cyan', color=color)} {item['action']} · {item['path']}")
            print(f"    {_paint('Metric:', 'dim', color=color)} {item['metric']}")
            print(f"    {_paint('Safety:', 'yellow', color=color)} {item['safety']}")
    if threads:
        print(f"\n{_paint('Top threads', 'bold', 'cyan', color=color)}")
        model_w = max([min(28, len(row["model"])) for row in threads] + [12])
        th_head = (f"  {'Provider':<12} {'UTC date':<10} {'Thread':<15} {'Model':<{model_w}} "
                   f"{'Kind':<8} {'Turns':>6} {'Disk':>9} {'Trigger':<26} Top category")
        print(_paint(th_head, "bold", color=color))
        print(_paint(f"  {_rule(len(th_head) - 2)}", "dim", color=color))
        for row in threads:
            field = "friction_rate" if row["metric_name"] == "max_context_share" else ""
            model = row["model"] if len(row["model"]) <= model_w else row["model"][:model_w - 3] + "..."
            trigger = f"{row['metric_name']} {_format(row['metric_value'], field)}"
            print(f"  {row['provider']:<12} {(row['utc_date'] or 'n/a'):<10} {row['session_hash']:<15} "
                  f"{model:<{model_w}} {row['kind']:<8} {row['turns']:>6,} {row['size_mb']:>6,.2f} MB "
                  f"{trigger:<26} {row['top_category'] or 'n/a'}")
    if report.get("local_sessions"):
        print(f"\n{_paint('Local threads', 'bold', 'cyan', color=color)}")
        for row in report["local_sessions"]:
            print(f"  {row['provider']}  {row['session_hash']}  {_local_thread_text(row)}")
    inventory = report["cold_start_inventory"]
    print(f"\n{_paint('Cold-start inventory', 'bold', 'cyan', color=color)} ({inventory['scope']})")
    print(f"  {'Shared skills':<13}  {_inventory_count(inventory['shared_skills'])}")
    for provider, inv in inventory["by_provider"].items():
        rules = inv["rules"]
        plugins = f" · Plugin skills {_inventory_count(inv['plugin_skills'])}" if "plugin_skills" in inv else ""
        print(f"  {provider:<13}  Rules {_inventory_count(rules)} ({_format(rules['lines'])} lines,"
              f" ~{_format(rules['tokens_estimate'])} tokens,"
              f" {_format(rules['lines_over_budget'])} lines over budget)"
              f" · MCP configured {_inventory_count(inv['mcp'])}"
              f" · MCP observed {_inventory_count(inv['mcp']['observed_in_window'])}"
              f" · User skills {_inventory_count(inv['skills'])}{plugins}"
              f" · Hooks {_inventory_count(inv['hooks'])}")
        if startup := inv.get("observed_startup"):
            if startup["initial_skill_samples"]:
                print(f"  {provider:<13}  Initial skill listings ({startup['initial_skill_samples']:,})"
                      f" · Median {_format(startup['p50_initial_skill_count'])} skills"
                      f" · ~{_format(startup['p50_initial_skill_tokens_estimate'])} tokens")
            if startup["prompt_snapshots"]:
                print(f"  {provider:<13}  Prompt snapshots ({startup['prompt_snapshots']:,})"
                      f" · Median {_format(startup['p50_system_prompt_chars'])} system prompt characters")
    if expanded:
        attribution = report["error_attribution"]
        row = report["overall"]
        print(f"\n{_paint('Error attribution', 'bold', 'cyan', color=color)}")
        print(f"  Tool error rate {_format(row['tool_error_rate'], 'tool_error_rate')} · "
              f"{row['friction_errors']:,} harness · {row['agent_or_env_errors']:,} agent/environment · "
              f"{row['work_external_errors']:,} work/external · {row['api_errors']:,} standalone API errors"
              f" · {row['hook_denials']:,} hook denials")
        if codex := report["by_provider"].get("codex"):
            print(f"  Codex tool failures {codex['tool_errors']:,} · Inner nonzero process exits "
                  f"{attribution['inner_nonzero_process_exits']:,} · "
                  f"Affected wrappers {attribution['wrappers_with_nonzero_process_exits']:,}")
            if by_wrapper := attribution["inner_nonzero_by_wrapper"]:
                print("  Inner exits by wrapper " + ", ".join(f"{name} ({count})" for name, count in by_wrapper.items()))
        if (claude := report["by_provider"].get("claude-code")) and claude["hook_runs"]:
            print(f"  Claude Code hook denials {claude['hook_denials']:,} / "
                  f"{claude['hook_denial_observations']:,} observations "
                  f"({_format(claude['hook_denial_rate'], 'hook_denial_rate')})"
                  f" · {claude['stop_hook_runs']:,} Stop hook runs"
                  + (f" ({claude['stop_hook_denials']:,} blocks)" if "stop_hook_denials" in claude else ""))
        for key, title in (("by_category", "Tool errors by category"), ("friction_by_category", "Friction by category"),
                           ("top_block_reasons", "Top block reasons"), ("by_tool", "Tool errors by tool")):
            pairs = ", ".join(f"{name} ({count})" for name, count in attribution[key].items()) or "none"
            print(f"  {title:<24} {pairs}")
        for session in attribution["top_error_sessions"][:5]:
            print(f"  {session['provider']:<13} {session['session_hash']:<15}  {session['tool_errors']:>4} tool errors"
                  f"  {session['hook_denials']:>3} hook denials  {session['api_errors']:>3} API errors")
    if saved:
        print(_paint("Saved private snapshot.", "green", color=color))
    if thresholds_saved:
        print(_paint("Saved private thresholds.", "green", color=color))
        for note in cal_notes or ():
            print(f"  {_paint('Note:', 'yellow', color=color)} {note}")
    if html_saved:
        print(_paint("Saved private HTML report.", "green", color=color))


def _local_thread_text(row: dict) -> str:
    text = "  ".join(row[key] for key in ("project_label", "transcript_path") if key in row)
    encoding = sys.stdout.encoding or "utf-8"
    return text.encode(encoding, errors="backslashreplace").decode(encoding)


def _sessions_text(report: dict) -> None:
    color = _use_color()
    _coverage_text(report, color=color)
    head = (f"{'Provider':<14} {'Thread':<15} {'Turns':>6}  {'Avg context':>11}  {'Peak share':>10}  "
            f"{'Friction':>8}  {'Errors':>6}  {'Disk MB':>7}  {'Age (h)':>7}  {'Window source':<13}  Top category")
    print(_paint(head, "bold", color=color))
    print(_paint(_rule(len(head)), "dim", color=color))
    for row in report["sessions"]:
        share = _format(row["max_context_share"], "friction_rate")
        friction = _format(row["friction_rate"], "friction_rate")
        age = _format(row["age_hours_at_window_end"])
        print(f"{row['provider']:<14} {row['session_hash']:<15} {row['turns']:>6}  "
              f"{_format(row['avg_context_tokens'], 'avg_context_tokens'):>11}  {share:>10}  {friction:>8}  "
              f"{row['tool_errors']:>6}  {row['transcript_bytes'] / 1_000_000:>7.2f}  {age:>7}"
              f"  {row['window_source']:<13}  {next(iter(row['error_categories']), 'n/a')}")
        if local := _local_thread_text(row):
            print(f"  {local}")


def _delta_text(report: dict) -> None:
    color = _use_color()
    print(_paint("Harness Doctor delta", "bold", "cyan", color=color))
    for side in ("before", "after"):
        window = report[f"{side}_window"]
        coverage = report[f"{side}_coverage_status"] or "unknown"
        counts = report[f"{side}_coverage"]
        stale = [row["files_skipped_stale"] for row in counts.values() if "files_skipped_stale" in row]
        scan_details = f" · {sum(stale):,} stale files skipped" if stale else ""
        cov_txt = _paint(coverage, *_status_style(coverage), color=color)
        print(f"{side.capitalize()} UTC [{window['since_utc']}, {window['until_utc']})"
              f"  {window['duration_hours']:.2f} h  |  coverage {cov_txt}{scan_details}")
    if report["partial_after"]:
        print(_paint("Warning: the after window is still open.", "yellow", color=color))
    for side, step in report["recovery"].items():
        print(f"{side.capitalize()} window. {step}")
    primary = report["primary_metric"]
    if primary:
        print(f"Primary intervention metric {primary}")
    if report["at_mode"]:
        days = max(1, round(report["before_window"]["duration_hours"] / 24))
        print(f"Exploratory shifts across {days}-day windows can reflect normal changes in workload with the same configuration.")
    metric_width = max(len(metric.name) for metric in METRICS) + 2
    for title, rows in (("Overall", report["overall"]), *report["by_provider"].items()):
        print(f"\n{_paint(title, 'bold', 'cyan', color=color)}")
        for row in rows:
            name = row["metric"]
            marker = row["reason"] or f"{row['qualifying_baseline_days']} baseline / {row['qualifying_after_days']} after days"
            verdict = _paint(row["verdict"], *_status_style(row["verdict"]), color=color)
            print(f"  {name:<{metric_width}} {_format(row['before'], name):>12} -> {_format(row['after'], name):>12}"
                  f"  {verdict}  [{row['role']}, {marker}]")


def _delta(args) -> dict:
    selected = _providers(args.providers) if args.providers else None
    if args.at is not None:
        if args.snapshots or (args.days is not None and not 1 <= args.days <= 3650):
            raise UsageError("Use --at with a positive --days value and no snapshot paths.")
        try:
            day = date.fromisoformat(args.at)
            if day.isoformat() != args.at:
                raise ValueError
            pivot = datetime(day.year, day.month, day.day, tzinfo=timezone.utc).timestamp()
            span = (args.days or 7) * 86400
            now = time.time()
            datetime.fromtimestamp(pivot - span, timezone.utc)
        except (ValueError, OverflowError, OSError):
            raise UsageError("Use a valid UTC date in YYYY-MM-DD form.") from None
        if pivot > now:
            raise UsageError("Choose a split date at or before today.")
        providers = selected or list(ALL_PROVIDER_NAMES)
        end = min(now, pivot + span)
        salt = run_salt()
        before_data, after_data = _collect(providers, salt, Window(pivot - span, pivot), Window(pivot, end))
        before = build_snapshot(before_data, "before", pivot - span, pivot, providers)
        after = build_snapshot(after_data, "after", pivot, end, providers)
        return compute_delta(before, after, metric=args.metric, at_mode=True, partial_after=end < pivot + span)
    if len(args.snapshots) != 2 or args.days is not None:
        raise UsageError("Provide two snapshot paths or use --at YYYY-MM-DD.")
    try:
        before, after = (load_snapshot(Path(raw).expanduser()) for raw in args.snapshots)
        return compute_delta(before, after, metric=args.metric, providers=selected)
    except (OSError, ValueError, UnicodeError, OverflowError, RecursionError):
        raise UsageError("Cannot read the comparison. Use two valid schema 0.2 or 0.3 snapshots.") from None


def _local_row(row: dict, labels: LocalLabels) -> dict:
    result = {**row, **labels.sessions.get(row["session_hash"], {})}
    if project := labels.projects.get(row["project_hash"]):
        result["project_label"] = project
    return result


def _local_inventory(inventory: dict, labels: LocalLabels) -> dict:
    def add_names(row: dict, names: list[str]) -> dict:
        return {**row, "names": names} if names else row

    groups = {}
    for provider, row in inventory["by_provider"].items():
        names = labels.inventory[provider]
        group = {key: add_names(item, names.get(key, [])) for key, item in row.items()}
        group["mcp"] = {**group["mcp"], "observed_in_window": add_names(
            group["mcp"]["observed_in_window"], names["observed_in_window"],
        )}
        groups[provider] = group
    return {**inventory, "by_provider": groups,
            "shared_skills": add_names(inventory["shared_skills"], labels.inventory["shared"]["skills"])}


def _local_doctor(report: dict, findings: list[Finding], labels: LocalLabels) -> tuple[dict, list[Finding]]:
    sessions = [_local_row(row, labels) for row in report["sessions"]]
    sessions_by_hash = {row["session_hash"]: row for row in sessions}
    visible = [sessions_by_hash[row["session_hash"]] for row in report["top_threads"]]
    if not visible:
        visible = sorted(sessions, key=lambda row: row["first_seen_ts"] or 0, reverse=True)[:3]
    local_sessions = [
        {key: row[key] for key in ("provider", "session_hash", "project_label", "transcript_path") if key in row}
        for row in visible
    ]
    breakdown = {
        provider: {**groups, "by_project": [
            {**row, "project": labels.projects.get(row["project"], row["project"])}
            for row in groups["by_project"]
        ]} for provider, groups in report["cold_start_breakdown"].items()
    }
    shown = []
    for finding in findings:
        culprits = [
            {**row, "project": labels.projects.get(row["project"], row["project"])} if "project" in row else row
            for row in finding.culprits
        ]
        shown.append(replace(finding, culprits=culprits))
    attribution = report["error_attribution"]
    by_tool = {}
    for name, count in attribution["by_tool"].items():
        display = labels.servers.get(name, name)
        if display in attribution["by_tool"]:
            display = name
        by_tool[display] = by_tool.get(display, 0) + count
    return {
        **report, "privacy": {**report["privacy"], "mode": "local_labels", "contains_raw_paths": bool(sessions)},
        "sessions": sessions, "local_sessions": local_sessions, "findings": [finding.as_dict() for finding in shown],
        "cold_start_inventory": _local_inventory(report["cold_start_inventory"], labels),
        "cold_start_breakdown": breakdown, "error_attribution": {**attribution, "by_tool": by_tool},
    }, shown


def _repeats(args) -> int:
    if args.limit < 1 or args.min_sessions < 1:
        raise UsageError("Use positive values for --limit and --min-sessions.")
    if args.search == "" or args.project == "" or (args.project and remote_path(args.project)):
        raise UsageError("Use a local --project path and nonempty --search text.")
    providers = _providers(args.providers) if args.providers else list(repeats.PROVIDERS)
    if any(provider not in repeats.PROVIDERS for provider in providers):
        raise UsageError("Use --providers claude-code, codex, or both with repeats.")
    start, end = _bounds(args.window, args.until)
    project = Path(os.path.abspath(Path(args.project).expanduser())) if args.project else None
    salt = run_salt()
    reader = repeats.ActionReader(salt, project, args.search, args.reveal)
    data, = _collect(providers, salt, Window(start, end), action_reader=reader)
    coverage, status = scan_coverage(data, providers)
    report = repeats.summarize(data, reader, args.by, args.min_sessions, args.limit)
    report.update(window={"since_utc": utc(start), "until_utc": utc(end)}, coverage=coverage,
                  coverage_status=status, recovery=RECOVERY.get(status))
    if args.json:
        print(json.dumps(report, allow_nan=False))
    else:
        _coverage_text(report)
        print(f"{report['matched_calls']} matched calls | {report['skipped_unknown_project']} missing project | "
              f"{report['skipped_duplicates']} duplicate copies")
        print(f"Showing {len(report['groups'])} of {report['total_groups']} groups by {args.by} "
              f"across at least {args.min_sessions} session(s) per project.")
        if args.by == "family":
            print("Families can include unrelated tasks. Check the distinct inputs before proposing a tool.")
        for row in report["groups"]:
            label = row.get("project") or row["project_hash"]
            print(f"  {label}  {row['family']}  {row.get('input_hash', '')}".rstrip())
            counts = ", ".join(f"{n} {provider}" for provider, n in row["providers"].items())
            print(f"    {row['calls']} calls ({counts}) in {row['sessions']} sessions "
                  f"({row['subagent_sessions']} subagent) | {row['distinct_inputs']} distinct inputs")
            print(f"    Top session {row['top_session_share_pct']}% | {row['tool_errors']} tool errors | "
                  f"{row['inner_nonzero_exits']} inner nonzero exits")
            for example in row.get("examples", []):
                print(f"    {example['provider']}  {example['transcript'] or 'hidden'}  "
                      f"call line {example['call_line']}  result line {example['result_line']}")
        if report["groups"] and not args.reveal:
            print("Use --reveal locally to locate call and result lines in the transcripts.")
    return 3 if status in RECOVERY else 0


def _run(args) -> int:
    if args.version:
        if args.command:
            raise UsageError("Use --version on its own.")
        print(f"harness-doctor {__version__}")
        return 0
    if args.command == "repeats":
        return _repeats(args)
    if args.command in ("doctor", "delta") and args.html == "":
        raise SnapshotTargetError("Choose a new --html path or an existing Harness Doctor HTML report.")
    if args.command == "delta":
        report = _delta(args)
        statuses = {side: report[f"{side}_coverage_status"] for side in ("before", "after")}
        report["recovery"] = {side: RECOVERY[status] for side, status in statuses.items() if status in RECOVERY}
        if args.html is not None:
            from .report_html import render_delta_html

            write_html_report(render_delta_html(report, format_value=_format), Path(args.html).expanduser())
        if args.json:
            print(json.dumps(report, allow_nan=False))
        else:
            _delta_text(report)
            if "partial_coverage" in statuses.values():
                print(_paint("Warning: coverage is partial. Check the coverage statuses above.",
                             "yellow", color=_use_color()))
            if args.html is not None:
                print(_paint("Saved private HTML report.", "green", color=_use_color()))
        return 3 if all(status in RECOVERY for status in statuses.values()) else 0

    if args.command == "sessions" and args.sort not in SORTS:
        raise UsageError(f"Valid --sort keys are {', '.join(SORTS)}.")
    providers = _providers(args.providers)
    start, end = _bounds(args.window, args.until)
    save = args.save if args.command == "doctor" else None
    if (args.command == "doctor" and args.max_rule_lines < 0) or (args.command == "sessions" and args.limit < 0):
        raise UsageError("Use a nonnegative limit.")
    if args.command == "doctor" and args.full and not args.json:
        raise UsageError("Use --full with --json.")
    thresholds_path = None
    profile = None
    overrides = []
    cal_notes: list[str] = []
    if args.command == "doctor":
        if args.thresholds == "":
            raise SnapshotTargetError("Choose a new --thresholds path or an existing Harness Doctor thresholds file.")
        thresholds_path = Path(args.thresholds).expanduser() if args.thresholds else default_thresholds_path()
        try:
            profile = load_thresholds(
                thresholds_path,
                explicit=bool(args.thresholds and not args.calibrate and not args.set),
            )
            overrides = [parse_override(spec) for spec in (args.set or ())]
        except ValueError as error:
            raise UsageError(str(error)) from None
    salt = run_salt(persist=save is not None)
    reveal = args.reveal or not (args.json or args.redact) and sys.stdout.isatty()
    labels = LocalLabels(salt) if reveal else None
    data, = _collect(providers, salt, Window(start, end), labels=labels)
    if args.command == "sessions":
        coverage, status = scan_coverage(data, providers)
        rows = rank_sessions(data, end, SORTS[args.sort], args.limit)
        report = {
            "schema_version": SCHEMA_VERSION, "window": window_info(args.window, start, end),
            "coverage_status": status, "coverage": coverage, "recovery": RECOVERY.get(status),
            "sort": args.sort, "sessions": [_local_row(row, labels) for row in rows] if labels else rows,
        }
        if args.json:
            print(json.dumps(report, allow_nan=False))
        else:
            _sessions_text(report)
    else:
        from .inventory import cold_start_inventory

        report = build_snapshot(data, args.window, start, end, providers)
        status = report["coverage_status"]
        report["recovery"] = RECOVERY.get(status)
        report["cold_start_inventory"] = cold_start_inventory(
            providers, args.max_rule_lines, data, salt, duration_hours=report["window"]["duration_hours"],
            cold_p50={provider: row[COLD_P50] for provider, row in report["by_provider"].items()}, labels=labels,
        )
        for provider, groups in report["cold_start_breakdown"].items():
            if startup := groups.get("observed_startup"):
                report["cold_start_inventory"]["by_provider"][provider]["observed_startup"] = startup
        thresholds_saved = False
        if args.calibrate:
            profile, cal_notes = calibrate_profile(report, profile)
            report["calibration_notes"] = cal_notes
        if overrides:
            profile = apply_overrides(profile, overrides)
        if args.calibrate or overrides:
            write_thresholds(json.dumps(profile, indent=2, allow_nan=False) + "\n", thresholds_path)
            thresholds_saved = True
        consumption = evaluate_consumption(report, profile)
        report["consumption_analysis"] = consumption
        findings = diagnose_snapshot(report, thresholds=profile, consumption=consumption)
        threads = top_threads(report)
        report["findings"] = [finding.as_dict() for finding in findings]
        report["top_threads"] = threads
        if save is not None:
            target = None if save is True else Path(save).expanduser()
            stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
            write_snapshot(report, target, f"doctor-{args.window}-{stamp}")
        if args.html is not None:
            from .report_html import render_doctor_html

            write_html_report(
                render_doctor_html(
                    report, findings, threads,
                    expanded=args.errors, format_value=_format, consumption=consumption,
                ),
                Path(args.html).expanduser(),
            )
        if labels is not None:
            report, findings = _local_doctor(report, findings, labels)
        if args.json and args.full:
            printed = dict(report)
            cuts = suggest_cuts(report)
            if cuts:
                printed["suggestions"] = cuts
            print(json.dumps(printed, allow_nan=False))
        elif args.json:
            sys.stdout.write(compact_json(report, findings, threads, expanded=args.errors, consumption=consumption))
        else:
            _doctor_text(
                report, findings, threads, args.errors, save is not None, args.html is not None,
                consumption=consumption, thresholds_saved=thresholds_saved, cal_notes=cal_notes,
            )
    return 3 if status in RECOVERY else 0


def main(argv: list[str] | None = None) -> int:
    words = list(sys.argv[1:] if argv is None else argv)
    if not words or words[0].startswith("-") and words[0] not in ("--version", "-V", "--help", "-h"):
        words.insert(0, "doctor")
    json_requested = "--json" in words
    parser = _parser(json_requested)
    try:
        args = parser.parse_args(words)
        if not (args.command or args.version):
            raise UsageError("Choose doctor, delta, sessions, or repeats.")
        return _run(args)
    except (UsageError, SaltError, SnapshotTargetError) as error:
        message = str(error)
    except (OSError, ValueError, UnicodeError, OverflowError, RecursionError, RuntimeError):
        message = "Cannot complete the command. Check the local state and file permissions."
    if json_requested:
        print(json.dumps({"error": message}))
    print(f"harness-doctor: {message}", file=sys.stderr)
    return 2
