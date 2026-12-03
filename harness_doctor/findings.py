"""Rank a small set of findings and build the agent diagnosis."""

import json
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone

from . import __version__
from .errors import FRICTION
from .metrics import STRAIN_AVERAGE, STRAIN_PEAK
from .thresholds import evaluate_consumption, resolve_threshold


DIAGNOSIS_SCHEMA = "harness-doctor.diagnosis/1"
DIAGNOSIS_LIMIT = 8_000
CONFIG = {
    "claude-code": {"rules": "$CLAUDE_CONFIG_DIR/CLAUDE.md or ~/.claude/CLAUDE.md",
                    "hooks": "$CLAUDE_CONFIG_DIR/settings.json or ~/.claude/settings.json",
                    "skills": "$CLAUDE_CONFIG_DIR/skills or ~/.claude/skills",
                    "mcp": "Claude Code user MCP settings"},
    "codex": {"rules": "$CODEX_HOME/AGENTS.md or ~/.codex/AGENTS.md",
              "hooks": "$CODEX_HOME/hooks.json or ~/.codex/hooks.json",
              "skills": "$CODEX_HOME/skills or ~/.codex/skills", "mcp": "$CODEX_HOME/config.toml or ~/.codex/config.toml"},
    "antigravity": {"rules": "~/.gemini/GEMINI.md", "hooks": "~/.gemini/config/hooks.json or ~/.gemini/settings.json",
                    "skills": "~/.gemini/config/skills or ~/.gemini/skills",
                    "mcp": "~/.gemini/antigravity/mcp_config.json or ~/.gemini/settings.json"},
}
SAFETY = "Check ownership, references, and rollback before disabling configuration."
SUMMARY_FIELDS = (
    "sessions", "completed_tool_calls", "friction_rate", "agent_or_env_rate",
    "tool_error_rate", "avg_context_tokens", "main_cold_start_count",
    "main_cold_start_avg_context_tokens", "main_cold_start_avg_cache_write_tokens", "cache_read_per_tool",
)


@dataclass(frozen=True, slots=True)
class Lever:
    action: str
    reversible: bool
    target_config_logical_path: str
    steps: list[str]
    disables_config: bool = False


@dataclass(frozen=True, slots=True)
class Verify:
    metric: str
    command: str
    earliest_date: str


@dataclass(frozen=True, slots=True)
class Finding:
    id: str
    severity: str
    provider: str
    title: str
    observed: float
    threshold: float
    unit: str
    denominator: int
    culprits: list[dict]
    levers: list[Lever]
    deletion_safety_check: str | None
    verify: Verify
    evidence_note: str
    threshold_source: str = "default"
    threshold_intent: str = "default"

    def as_dict(self) -> dict:
        result = asdict(self)
        for lever in result["levers"]:
            del lever["disables_config"]
        if self.deletion_safety_check is None:
            del result["deletion_safety_check"]
        if self.threshold_source == "default":
            del result["threshold_source"]
            del result["threshold_intent"]
        return result


def _cold_start_lever(paths: dict, inventory: dict, shared: dict, observed: float | None) -> tuple[Lever, float | None]:
    rules = inventory.get("rules", {}).get("tokens_estimate")
    skills = inventory.get("skills", {}).get("description_tokens_estimate")
    shared_tokens = shared.get("description_tokens_estimate")
    mcp = inventory.get("mcp", {}).get("count")
    skill_total = (skills or 0) + (shared_tokens or 0)
    estimated = (rules or 0) + skill_total
    known = any(value is not None for value in (rules, skills, shared_tokens))
    share = round(100 * estimated / observed, 1) if observed and known else None
    if share is not None and share < 25:
        if mcp:
            return Lever(
                "Inspect cold-start sources outside user rules",
                True,
                paths["mcp"],
                [
                    "Check MCP tool schemas, plugins, and project configuration loaded on turn 1.",
                    "Keep a backup before disabling any optional server or plugin.",
                ],
                True,
            ), share
        return Lever(
            "Inspect cold-start sources outside user rules",
            True,
            "thread settings",
            [
                "Check project configuration, plugins, and built-in prompts loaded on turn 1.",
                "Compare against a minimal main-thread start.",
            ],
        ), share
    if skill_total and skill_total >= (rules or 0):
        path = "~/.agents/skills" if (shared_tokens or 0) > (skills or 0) else paths["skills"]
        return Lever("Test one shorter skill description", True, path,
                     ["Save a copy. Shorten one description and measure a new main thread."]), share
    if rules:
        return Lever("Test one shorter user rule", True, paths["rules"],
                     ["Save a copy. Shorten one rule and measure a new main thread."]), share
    if mcp:
        return Lever("Test one optional MCP server", True, paths["mcp"],
                     ["Back up the settings. Disable one optional server for a controlled trial."], True), share
    return Lever("Test a minimal main-thread start", True, "thread settings",
                 ["Start a new main thread with a short task and measure its first turn."]), share


def _cold_start(row: dict, paths: dict, inventory: dict, shared: dict):
    observed = row["main_cold_start_avg_context_tokens"]
    rules = inventory.get("rules", {}).get("tokens_estimate")
    skills = inventory.get("skills", {}).get("description_tokens_estimate")
    shared_tokens = shared.get("description_tokens_estimate")
    mcp = inventory.get("mcp", {}).get("count")
    lever, share = _cold_start_lever(paths, inventory, shared, observed)
    culprits = [{"rule_tokens_estimate": rules, "skill_description_tokens_estimate": skills,
                 "shared_skill_description_tokens_estimate": shared_tokens, "mcp_servers": mcp,
                 "estimated_inventory_pct_of_cold_start": share}]
    note = "Rule and skill sizes are estimates. MCP server counts give no token estimate for tool schemas."
    if share is not None and share < 25:
        note += (" Most cold-start tokens are outside the measured inventory. Built-in prompts, project configuration,"
                 " plugins, MCP tool schemas and task input can contribute.")
    return ("cold-start", "Large main-thread cold starts", observed, 45_000, "tokens",
            row["main_cold_start_context_count"], culprits, lever, "main_cold_start_avg_context_tokens", note)


def _checks(row: dict, sessions: list[dict], paths: dict, inventory: dict, shared: dict):
    errors = Counter()
    for session in sessions:
        errors.update({name: count for name, count in session["error_categories"].items() if name in FRICTION})
    completed = row["completed_tool_calls"]

    yield _cold_start(row, paths, inventory, shared)
    yield ("tool-errors", "Harness friction", row["friction_rate"], .08, "rate", completed,
           [{"category": name, "count": count} for name, count in errors.most_common(2)],
           Lever("Test one targeted tool change", True, "agent tool settings",
                 ["Check which control caused the error.", "Keep the previous setting for rollback."]),
           "friction_rate", "Counts harness errors per completed tool call.")
    yield ("agent-env", "Agent or environment tool failures", row.get("agent_or_env_rate"), .05, "rate", completed,
           [{"agent_or_env_errors": row.get("agent_or_env_errors", 0)}],
           Lever("Inspect timeout and missing-path failures", True, "agent tool settings",
                 ["Check top failing tools with --errors and verify paths, working directories, and command timeouts."]),
           "agent_or_env_rate", "Counts timeout and file_not_found tool outcomes per completed call.")
    yield ("avg-context", "Large average prompt context", row.get("avg_context_tokens"), 250_000, "tokens",
           row.get("context_count", 0),
           [{"p95_context_tokens": row.get("p95_context_tokens"), "prompt_tokens_sum": row.get("prompt_tokens_sum")}],
           Lever("Split long tasks into bounded handoffs", True, "thread settings",
                 ["Start a fresh thread after major phases and keep rule/MCP instructions compact."]),
           "avg_context_tokens", "Mean active context across turns with recorded token usage.")
    yield ("cache-waste", "High cache reads per tool", row["cache_read_per_tool"], 100_000, "tokens/tool", completed,
           [{"cache_read_tokens": row["cache_read_sum"]}],
           Lever("Test a bounded thread", True, "thread settings",
                 ["Start a new thread with a short handoff.", "Keep the original thread available."]),
           "cache_read_per_tool", "Workload and tool frequency affect this ratio.")
    sources = Counter(source for session in sessions if session["max_context_share"] is not None
                      for source in session["window_sources"])
    note = (f"A thread qualifies at {STRAIN_AVERAGE:.0%} average or {STRAIN_PEAK:.0%} peak context use."
            " The rate includes threads with a usable capacity estimate.")
    if sources["default"] or sources["inferred"]:
        note += " Capacity estimates use model defaults or inferred tiers where applicable."
    yield ("ctx-bloat", "Threads near their context limit", row["strained_thread_rate"],
           .20, "rate", row["context_threads"],
           [{"strained_threads": row["strained_threads"], "threads_using_default_capacity": sources["default"],
             "threads_using_inferred_capacity": sources["inferred"]}],
           Lever("Test a short handoff", True, "thread settings",
                 ["Move one bounded task to a fresh thread.", "Keep the original thread available."]),
           "strained_thread_rate", note)
    yield ("hook-latency", "Slow hooks", row["hook_latency_p50_ms"], 250, "ms", row["hook_latency_samples"],
           [{"hook_runs": row["hook_runs"], "hook_denials": row["hook_denials"]}],
           Lever("Pause one optional hook", True, paths["hooks"],
                 ["Back up the settings. Disable one optional hook and time a trial."], True),
           "hook_latency_p50_ms", "The median uses hook runs with a recorded duration.")
    if row["hook_denials"] >= 3:
        yield ("hook-denials", "Hooks blocked progress", row["hook_denial_rate"], .03, "rate", row["hook_runs"],
               [{"hook_denials": row["hook_denials"]}],
               Lever("Review one hook decision", True, paths["hooks"],
                     ["Confirm the expected decision.", "Test a reversible change to the input or optional hook."]),
               "hook_denial_rate", "A denial can be an intended policy decision.")


def _pace_finding(
    provider: str,
    row: dict,
    cons: dict,
    paths: dict,
    inventory: dict,
    shared: dict,
    tomorrow: str,
    earliest: str,
    thresholds: dict | None,
) -> tuple[float, Finding] | None:
    if cons.get("status") not in ("fast", "budget_exceeded"):
        return None
    root_cause = cons.get("root_cause") or "workload_driven"
    drivers = cons.get("drivers") or []
    quota = cons.get("quota")
    observed = threshold = unit = None
    thr_src, thr_intent = "default", "default"
    if quota and quota.get("max_pace_ratio") is not None and cons.get("pace_threshold") and quota["max_pace_ratio"] >= cons["pace_threshold"]:
        observed, threshold, unit = quota["max_pace_ratio"], cons["pace_threshold"], "x"
        _, thr_src, thr_intent = resolve_threshold(thresholds, provider, "quota_pace_ratio")
    elif cons.get("burn_vs_baseline") is not None and cons.get("burn_threshold") and cons["burn_vs_baseline"] >= cons["burn_threshold"]:
        observed, threshold, unit = cons["burn_vs_baseline"], cons["burn_threshold"], "x"
        _, thr_src, thr_intent = resolve_threshold(thresholds, provider, "burn_vs_baseline_ratio")
    else:
        for metric_name, key in (("daily_non_cache_tokens", "non_cache_tokens_per_day"),
                                 ("daily_total_tokens", "tokens_per_day")):
            thr, src, intent = resolve_threshold(thresholds, provider, metric_name)
            val = cons.get(key)
            if thr is not None and val is not None and val >= thr:
                observed, threshold, unit, thr_src, thr_intent = val, thr, "tokens/day", src, intent
                break
        if observed is None and quota and quota.get("max_used_percent") is not None:
            observed, threshold, unit = quota["max_used_percent"], 80.0, "%"

    if observed is None or threshold is None or unit is None:
        return None

    primary_driver = drivers[0] if drivers else None
    if primary_driver == "cold_start_bloat":
        lever, _ = _cold_start_lever(paths, inventory, shared, row.get("main_cold_start_avg_context_tokens"))
        verify_metric = "main_cold_start_avg_context_tokens"
    elif primary_driver == "context_cache_thrash":
        lever = Lever("Test a bounded thread handoff", True, "thread settings",
                      ["Start a fresh thread with a compact handoff before context size compounds."])
        verify_metric = "cache_read_per_tool"
    elif primary_driver == "retry_churn":
        lever = Lever("Eliminate recurring tool or environment errors", True, "agent tool settings",
                      ["Run with --errors to inspect repeated permission, hook, missing-path, or timeout retries."])
        verify_metric = "friction_rate"
    elif primary_driver == "subagent_fanout":
        lever = Lever("Tighten subagent delegation scope", True, "thread settings",
                      ["Limit concurrent subagent spawning and pass concise scoped briefs."])
        verify_metric = "avg_context_tokens"
    else:
        lever = Lever("No harness regression detected; activity volume drove consumption", True, "thread settings",
                      ["Per-call efficiency matches normal bounds. Split deep work or use a lighter model to slow spend."])
        verify_metric = "avg_context_tokens"

    titles = {
        "harness_related": "Fast subscription consumption (harness-related)",
        "mixed": "Fast subscription consumption (mixed)",
        "workload_driven": "Fast subscription consumption (workload-driven)",
    }
    culprit = {
        "root_cause": root_cause,
        "drivers": ", ".join(drivers) if drivers else "none",
        "non_cache_tokens_per_day": round(cons["non_cache_tokens_per_day"]) if cons.get("non_cache_tokens_per_day") is not None else None,
        "burn_vs_baseline": cons.get("burn_vs_baseline"),
        "volume_vs_baseline": cons.get("volume_vs_baseline"),
    }
    if quota:
        culprit["quota_used_pct"] = quota.get("max_used_percent")
        culprit["quota_pace"] = quota.get("max_pace_ratio")
    if cons.get("top_burn_threads"):
        culprit["top_burn_share_pct"] = cons["top_burn_threads"][0].get("share_of_tokens")

    denom = row.get("turns") or row.get("completed_tool_calls") or 1
    magnitude = observed / threshold if threshold else 1.0
    severity = "high" if cons["status"] == "budget_exceeded" or magnitude >= 2 else "medium"
    weight = 0.7 if root_cause == "workload_driven" else 1.2
    impact = magnitude * weight * min(denom, 100) / 100
    note = ("Harness inefficiency is inflating token burn per turn or tool call." if root_cause == "harness_related"
            else "Both higher activity volume and harness overhead are driving faster consumption." if root_cause == "mixed"
            else "No harness regression crossed guardrails; higher activity volume drove consumption.")
    command = f"harness-doctor delta --at {tomorrow} --days 7 --providers {provider} --metric {verify_metric}"
    finding = Finding(
        "usage-pace", severity, provider, titles[root_cause], observed, threshold, unit, denom, [culprit],
        [lever], SAFETY if lever.disables_config else None, Verify(verify_metric, command, earliest), note,
        thr_src, thr_intent,
    )
    return impact, finding


def diagnose_snapshot(
    snapshot: dict,
    *,
    thresholds: dict | None = None,
    consumption: dict | None = None,
) -> list[Finding]:
    if snapshot.get("coverage_status") not in ("observed", "partial_coverage"):
        return []
    tomorrow = datetime.now(timezone.utc).date() + timedelta(days=1)
    earliest = (tomorrow + timedelta(days=7)).isoformat()
    inventory = snapshot.get("cold_start_inventory", {})
    if consumption is None:
        consumption = evaluate_consumption(snapshot, thresholds)
    strongest = {}
    for provider, row in snapshot["by_provider"].items():
        sessions = [session for session in snapshot["sessions"] if session["provider"] == provider]
        prov_inv = inventory.get("by_provider", {}).get(provider, {})
        shared = inventory.get("shared_skills", {})
        for check in _checks(row, sessions, CONFIG[provider], prov_inv, shared):
            key, title, observed, threshold, unit, denominator, culprits, lever, metric, note = check
            resolved_thr, thr_src, thr_intent = resolve_threshold(thresholds, provider, metric)
            if resolved_thr is None:
                continue
            threshold = resolved_thr
            if thr_src == "default":
                if key == "agent-env" and (row.get("agent_or_env_errors", 0) < 3 or row.get("completed_tool_calls", 0) < 10):
                    continue
                if key == "avg-context" and row.get("context_count", 0) < 10:
                    continue
            if observed is None or observed < threshold:
                continue
            magnitude = observed / threshold
            severity = "high" if magnitude >= 2 and denominator >= 20 else "medium"
            command = f"harness-doctor delta --at {tomorrow} --days 7 --providers {provider} --metric {metric}"
            verify = Verify(metric, command, earliest)
            finding = Finding(key, severity, provider, title, observed, threshold, unit, denominator, culprits,
                              [lever], SAFETY if lever.disables_config else None, verify, note, thr_src, thr_intent)
            impact = magnitude * min(denominator, 100) / 100
            if key not in strongest or impact > strongest[key][0]:
                strongest[key] = impact, finding
        pace = _pace_finding(provider, row, consumption["by_provider"].get(provider, {}),
                             CONFIG[provider], prov_inv, shared, tomorrow.isoformat(), earliest, thresholds)
        if pace is not None and ("usage-pace" not in strongest or pace[0] > strongest["usage-pace"][0]):
            strongest["usage-pace"] = pace
    return [finding for _, finding in sorted(strongest.values(), key=lambda result: -result[0])[:3]]


def top_threads(snapshot: dict) -> list[dict]:
    rows = []
    for row in snapshot["sessions"]:
        top_category = next(iter(row["error_categories"]), None)
        disk = row["transcript_bytes"] / 1_000_000
        peak = row["max_context_share"] or 0
        candidates = [(disk / 20, "size_mb", disk), (peak / STRAIN_PEAK, "max_context_share", peak)]
        if row["friction_errors"]:
            candidates.append((1 + row["friction_errors"] / 3, "friction_errors", row["friction_errors"]))
        if row["tool_errors"]:
            candidates.append((1 + row["tool_errors"] / 4, "tool_errors", row["tool_errors"]))
        score, metric, value = max(candidates)
        if score < 1:
            continue
        if metric == "friction_errors":
            top_category = next(key for key in row["error_categories"] if key in FRICTION)
        timestamp = row["first_seen_ts"]
        day = datetime.fromtimestamp(timestamp, timezone.utc).date().isoformat() if timestamp is not None else None
        model = row["models"][0] if len(row["models"]) == 1 else "multiple" if row["models"] else "unknown"
        rows.append((score, {
            "provider": row["provider"],
            "utc_date": day,
            "session_hash": row["session_hash"],
            "model": model if len(model) <= 80 else "unknown",
            "kind": row["kind"],
            "turns": row["turns"],
            "size_mb": round(disk, 2),
            "metric_name": metric,
            "metric_value": round(value, 4),
            "top_category": top_category,
        }))
    return [row for _, row in sorted(rows, key=lambda ranked: -ranked[0])[:3]]


def _concise(row: dict) -> dict:
    return {key: round(row[key], 6) if isinstance(row[key], float) else row[key] for key in SUMMARY_FIELDS}


def compact_json(
    snapshot: dict,
    findings: list[Finding],
    threads: list[dict],
    *,
    expanded: bool = False,
    consumption: dict | None = None,
) -> str:
    status = snapshot["coverage_status"]
    recovery = snapshot["recovery"]
    coverage = {provider: {key: value for key, value in row.items()
                           if status != "observed" or key not in ("roots_logical", "roots_existing")}
                for provider, row in snapshot["coverage"].items()}
    if consumption is None:
        consumption = evaluate_consumption(snapshot, None)
    compact_cons = {
        "calibrated": consumption["calibrated"],
        "by_provider": {
            p: {
                "non_cache_per_day": round(row["non_cache_tokens_per_day"]) if row.get("non_cache_tokens_per_day") is not None else None,
                "total_per_day": round(row["tokens_per_day"]) if row.get("tokens_per_day") is not None else None,
                "burn_vs_baseline": row.get("burn_vs_baseline"),
                "status": row["status"],
                **({"root_cause": row["root_cause"]} if row.get("root_cause") else {}),
                **({"drivers": row["drivers"]} if row.get("drivers") else {}),
                **({"quota_used_pct": row["quota"]["max_used_percent"], "quota_pace": row["quota"]["max_pace_ratio"]}
                   if row.get("quota") else {}),
            }
            for p, row in consumption["by_provider"].items()
            if snapshot["by_provider"].get(p, {}).get("turns") or row.get("quota")
        },
    }
    diagnosis = {
        "schema": DIAGNOSIS_SCHEMA,
        "version": __version__,
        "health": "no_data" if recovery else "attention" if findings or status != "observed" else "healthy",
        "window": snapshot["window"],
        "coverage": coverage,
        "coverage_status": status,
        "headline": _concise(snapshot["overall"]),
        "by_provider": {name: _concise(row) for name, row in snapshot["by_provider"].items()},
        "consumption": compact_cons,
        "inventory": snapshot["cold_start_inventory"],
        "top_threads": threads.copy(),
        "findings": [finding.as_dict() for finding in findings],
        "recovery": recovery,
    }
    if expanded:
        errors = snapshot["error_attribution"]
        tools = list(errors["by_tool"].items())
        diagnosis["error_attribution"] = {
            "by_category": errors["by_category"], "by_bucket": errors["by_bucket"],
            "friction_by_category": errors["friction_by_category"], "api_errors": snapshot["overall"]["api_errors"],
            "by_tool": dict(tools[:12]), "other_tool_errors": sum(count for _, count in tools[12:]),
            "top_error_sessions": errors["top_error_sessions"][:3],
        }

    def encode() -> str:
        return json.dumps(diagnosis, ensure_ascii=True, separators=(",", ":"), allow_nan=False) + "\n"

    output = encode()
    while len(output.encode("utf-8")) >= DIAGNOSIS_LIMIT:
        if diagnosis["top_threads"]:
            diagnosis["top_threads"].pop()
        elif expanded and diagnosis["error_attribution"]["top_error_sessions"]:
            diagnosis["error_attribution"]["top_error_sessions"].pop()
        elif "by_provider" in diagnosis["consumption"]:
            diagnosis["consumption"] = {"calibrated": compact_cons["calibrated"]}
        elif diagnosis["findings"]:
            diagnosis["findings"].pop()
        else:
            # The fixed keys, bounded provider set, and scalar counters fit on their own.
            diagnosis["coverage"] = {name: {"status": row["status"]} for name, row in coverage.items()}
            output = encode()
            break
        output = encode()
    if len(output.encode("utf-8")) >= DIAGNOSIS_LIMIT:
        raise ValueError("Diagnosis exceeds its output budget")
    return output
