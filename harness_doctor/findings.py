"""Rank a small set of findings and build the agent diagnosis."""

import json
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone

from . import __version__
from .errors import FRICTION
from .metrics import STRAIN_AVERAGE, STRAIN_PEAK
from .suggestions import suggest_cuts
from .thresholds import COLD_P50, evaluate_consumption, resolve_threshold


DIAGNOSIS_SCHEMA = "harness-doctor.diagnosis/1"
DIAGNOSIS_LIMIT = 8_000
CONFIG = {
    "claude-code": {"rules": "$CLAUDE_CONFIG_DIR/CLAUDE.md or ~/.claude/CLAUDE.md",
                    "hooks": "$CLAUDE_CONFIG_DIR/settings.json or ~/.claude/settings.json",
                    "skills": "$CLAUDE_CONFIG_DIR/skills or ~/.claude/skills",
                    "mcp": "~/.claude.json or .mcp.json",
                    "plugins": "$CLAUDE_CONFIG_DIR/plugins or ~/.claude/plugins"},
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
    "main_cold_start_avg_context_tokens", COLD_P50, "main_cold_start_avg_cache_write_tokens", "cache_read_per_tool",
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
    earliest_date: str | None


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
        for key in ("observed", "threshold"):
            if isinstance(result[key], float):
                result[key] = round(result[key], 6)
        culprits = [{key: value for key, value in row.items() if value is not None} for row in self.culprits]
        result["culprits"] = [row for row in culprits if row]
        for lever in result["levers"]:
            del lever["disables_config"]
        if self.deletion_safety_check is None:
            del result["deletion_safety_check"]
        if self.threshold_source == "default":
            del result["threshold_source"]
            del result["threshold_intent"]
        return result


def _cold_start_lever(paths: dict, inventory: dict, shared: dict,
                      observed: float | None, startup: dict | None = None) -> tuple[Lever, float | None]:
    rules = inventory.get("rules", {}).get("tokens_estimate")
    skills = inventory.get("skills", {}).get("description_tokens_estimate")
    shared_tokens = shared.get("description_tokens_estimate")
    plugins = inventory.get("plugin_skills", {}).get("description_tokens_estimate")
    mcp = inventory.get("mcp", {}).get("count") or inventory.get("mcp", {}).get("observed_in_window", {}).get("count")
    listed_tokens = (startup or {}).get("p50_initial_skill_tokens_estimate")
    skill_total = listed_tokens if listed_tokens is not None else sum(value or 0 for value in (skills, shared_tokens, plugins))
    estimated = (rules or 0) + skill_total
    known = any(value is not None for value in (rules, listed_tokens, skills, shared_tokens, plugins))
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
            paths.get("plugins", paths["rules"]),
            [
                "Check project configuration, plugins, and built-in prompts loaded on turn 1.",
                "Compare against a minimal main-thread start.",
            ],
        ), share
    if skill_total and skill_total >= (rules or 0):
        path = max(((skills or 0, paths["skills"]), (shared_tokens or 0, "~/.agents/skills"),
                    (plugins or 0, paths.get("plugins", paths["skills"]))), key=lambda item: item[0])[1]
        return Lever("Test one shorter skill description", True, path,
                     ["Back up and shorten one description. Measure a fresh thread."]), share
    if rules:
        return Lever("Test one shorter user rule", True, paths["rules"],
                     ["Save a copy. Shorten one rule and measure a new main thread."]), share
    if mcp:
        return Lever("Test one optional MCP server", True, paths["mcp"],
                     ["Back up the settings. Disable one optional server for a controlled trial."], True), share
    return Lever("Test a minimal main-thread start", True, paths["rules"],
                 ["Start a new main thread with a short task and measure its first turn."]), share


def _cold_start(row: dict, paths: dict, inventory: dict, shared: dict, breakdown: dict):
    observed = row[COLD_P50]
    rules = inventory.get("rules", {}).get("tokens_estimate")
    skills = inventory.get("skills", {})
    plugins = inventory.get("plugin_skills", {})
    shared_tokens = shared.get("description_tokens_estimate")
    mcp = inventory.get("mcp", {}).get("count")
    startup = breakdown.get("observed_startup", {})
    lever, share = _cold_start_lever(paths, inventory, shared, observed, startup)
    culprits = [{"rule_tokens_estimate": rules, "user_skill_count": skills.get("count"),
                 "skill_description_tokens_estimate": skills.get("description_tokens_estimate"),
                 "plugin_skill_count": plugins.get("count"),
                 "plugin_description_tokens_estimate": plugins.get("description_tokens_estimate"),
                 "shared_skill_description_tokens_estimate": shared_tokens, "mcp_servers": mcp,
                 "estimated_inventory_pct_of_cold_start": share}]
    if startup:
        culprits.append(startup)
    culprits.extend(rows[0] for rows in (breakdown.get("by_model"), breakdown.get("by_project")) if rows)
    note = "The median uses clean main-thread starts."
    if startup.get("p50_initial_skill_tokens_estimate") is not None:
        note += " The observed skill listing supplies the skill token estimate."
    if share is not None and share < 25:
        note += (" The measured estimates cover a small share of the median."
                 " Built-in prompts, project configuration, plugins, MCP schemas and task input can contribute.")
    return ("cold-start", "Large main-thread cold starts", observed, "tokens",
            row["main_cold_start_context_count"], culprits, lever, COLD_P50, note)


def _provider_errors(sessions: list[dict]) -> tuple[list[dict], dict[str, int]]:
    errors, reasons = Counter(), Counter()
    for session in sessions:
        errors.update({name: count for name, count in session["error_categories"].items() if name in FRICTION})
        reasons.update(session["top_block_reasons"])
    culprits = [{"category": name, "count": count} for name, count in errors.most_common(2)]
    return culprits, dict(sorted(reasons.items(), key=lambda pair: (-pair[1], pair[0]))[:3])


def _block_lever(reasons: dict, paths: dict, provider: str = "") -> Lever:
    reason = next(iter(reasons), None)
    if reason in ("bash_var_uncheckable", "bash_cd_before_vcs", "blocked_guard", "shell_syntax_block"):
        steps = ["Check the shell guard for the reported reason. Test a direct command or set the working directory separately."]
        if provider == "claude-code":
            steps.append(
                "If a scripted CLI helper triggers shell blocks, review its required tools and settings before isolating it "
                "with --no-session-persistence, explicit read-only --tools, --strict-mcp-config, and --setting-sources \"\"."
            )
            return Lever("Review shell invocation rules or isolate automated CLI helpers", True, paths["hooks"], steps)
        if provider == "codex":
            steps.append("For non-interactive scripted helpers that do not need resume, consider codex exec --ephemeral.")
        return Lever("Review shell invocation rules", True, paths["hooks"], steps)
    if reason in ("approval_required", "auto_mode_denial", "permission_denied", "pretooluse_hook_block"):
        return Lever("Review the recorded hook or permission decision", True, paths["hooks"],
                     ["Check which rule applied. Request approval when required."])
    if reason in ("edit_unread_file", "edit_stale_file", "edit_match_failed"):
        return Lever("Review tool-use instructions for edits", True, paths["rules"],
                     ["Read the current file and confirm that the edit matches exactly one location."])
    return Lever("Review tool-use instructions", True, paths["rules"],
                 ["Use --errors to select one repeated failure. Check the input against the tool requirements."])


def _context_lever(provider: str, paths: dict) -> Lever:
    if provider == "claude-code":
        return Lever("Split long tasks into bounded handoffs or cap auto-compaction", True, paths["hooks"],
                     ["Start a fresh thread after major phases and keep rule/MCP instructions compact.",
                      "In Claude Code settings.json, consider setting modelSettings.<model>.autoCompactWindow "
                      "(for example 300000) to prevent runaway context growth."])
    return Lever("Split long tasks into bounded handoffs", True, paths["rules"],
                 ["Start a fresh thread after major phases and keep rule/MCP instructions compact."])


def _checks(row: dict, sessions: list[dict], paths: dict, inventory: dict, shared: dict, breakdown: dict,
            error_culprits: list[dict], reasons: dict, provider: str = ""):
    completed = row["completed_tool_calls"]
    yield _cold_start(row, paths, inventory, shared, breakdown)
    yield ("tool-errors", "Harness friction", row["friction_rate"], "rate", completed,
           error_culprits + [{"block_reason": reason, "count": count} for reason, count in reasons.items()],
           _block_lever(reasons, paths, provider), "friction_rate", "Counts harness errors per completed tool call.")
    yield ("agent-env", "Agent or environment tool failures", row.get("agent_or_env_rate"), "rate", completed,
           [{"agent_or_env_errors": row.get("agent_or_env_errors", 0)}],
           Lever("Inspect timeout and missing-path failures", True, paths["rules"],
                 ["Check top failing tools with --errors and verify paths, working directories, and command timeouts."]),
           "agent_or_env_rate", "Counts timeout and file_not_found tool outcomes per completed call.")
    yield ("avg-context", "Large average prompt context", row.get("avg_context_tokens"), "tokens",
           row.get("context_count", 0),
           [{"p95_context_tokens": row.get("p95_context_tokens"), "prompt_tokens_sum": row.get("prompt_tokens_sum")}],
           _context_lever(provider, paths),
           "avg_context_tokens", "Mean active context across turns with recorded token usage.")
    yield ("cache-waste", "High cache reads per tool", row["cache_read_per_tool"], "tokens/tool", completed,
           [{"cache_read_tokens": row["cache_read_sum"]}],
           Lever("Test a bounded thread", True, paths["rules"],
                 ["Start a new thread with a short handoff.", "Keep the original thread available."]),
           "cache_read_per_tool", "Workload and tool frequency affect this ratio.")
    sources = Counter(source for session in sessions if session["max_context_share"] is not None
                      for source in session["window_sources"])
    note = (f"A thread qualifies at {STRAIN_AVERAGE:.0%} average or {STRAIN_PEAK:.0%} peak context use."
            " The rate includes threads with a usable capacity estimate.")
    if sources["default"] or sources["inferred"]:
        note += " Capacity estimates use model defaults or inferred tiers where applicable."
    yield ("ctx-bloat", "Threads near their context limit", row["strained_thread_rate"],
           "rate", row["context_threads"],
           [{"strained_threads": row["strained_threads"], "threads_using_default_capacity": sources["default"],
             "threads_using_inferred_capacity": sources["inferred"]}],
           Lever("Test a short handoff", True, paths["rules"],
                 ["Move one bounded task to a fresh thread.", "Keep the original thread available."]),
           "strained_thread_rate", note)
    yield ("hook-latency", "Slow hooks", row["hook_latency_p50_ms"], "ms", row["hook_latency_samples"],
           [{"hook_runs": row["hook_runs"], "hook_denials": row["hook_denials"]}],
           Lever("Pause one optional hook", True, paths["hooks"],
                 ["Back up the settings. Disable one optional hook and time a trial."], True),
           "hook_latency_p50_ms", "The median uses hook runs with a recorded duration.")
    yield ("hook-denials", "Hooks blocked progress", row["hook_denial_rate"], "rate", row["hook_denial_observations"],
           [{"hook_denials": row["hook_denials"]}],
           Lever("Review one hook decision", True, paths["hooks"],
                 ["Confirm the expected decision.", "Test a reversible change to the input or optional hook."]),
           "hook_denial_rate", "Tool results can record denials when hook logs are unavailable.")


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
    reasons: dict,
) -> tuple[float, Finding] | None:
    if cons.get("status") not in ("fast", "budget_exceeded"):
        return None
    root_cause = cons.get("root_cause")
    drivers = cons.get("drivers") or []
    quota = cons.get("quota")
    observed = threshold = unit = None
    thr_src, thr_intent = "default", "default"
    if cons.get("alert_pace_ratio") is not None:
        observed, threshold, unit = cons["alert_pace_ratio"], cons["pace_threshold"], "x"
        _, thr_src, thr_intent = resolve_threshold(thresholds, provider, "quota_pace_ratio")
    elif cons.get("alert_burn_ratio") is not None:
        observed, threshold, unit = cons["alert_burn_ratio"], cons["burn_threshold"], "x"
        _, thr_src, thr_intent = resolve_threshold(thresholds, provider, "burn_vs_baseline_ratio")
    else:
        for metric_name, key in (("daily_non_cache_tokens", "non_cache_tokens_per_day"),
                                 ("daily_total_tokens", "tokens_per_day")):
            thr, src, intent = resolve_threshold(thresholds, provider, metric_name)
            val = cons.get(key)
            if thr is not None and val is not None and val >= thr:
                observed, threshold, unit, thr_src, thr_intent = val, thr, "tokens/day", src, intent
                break
        if observed is None and quota:
            if quota.get("limit_hits"):
                observed, threshold, unit = quota["limit_hits"], 1, "limit hits"
            elif quota.get("max_used_percent") is not None:
                observed, threshold, unit = quota["max_used_percent"], 80.0, "%"

    if observed is None or threshold is None or unit is None:
        return None

    primary_driver = drivers[0] if drivers else None
    if primary_driver == "cold_start_bloat":
        lever, _ = _cold_start_lever(paths, inventory, shared, row.get(COLD_P50),
                                     inventory.get("observed_startup"))
        verify_metric = COLD_P50
    elif primary_driver == "context_cache_thrash":
        lever = Lever("Test a bounded thread handoff", True, paths["rules"],
                      ["Start a fresh thread with a compact handoff before context size compounds."])
        verify_metric = "cache_read_per_tool"
    elif primary_driver == "retry_churn":
        lever = _block_lever(reasons, paths)
        verify_metric = "friction_rate"
    elif primary_driver == "subagent_fanout":
        lever = Lever("Tighten subagent delegation scope", True, paths["rules"],
                      ["Limit concurrent subagent spawning and pass concise scoped briefs."])
        verify_metric = "avg_context_tokens"
    else:
        lever = Lever("Review workload and model choice", True, paths["rules"],
                      ["Use a lighter model or spread work over more time if you need to reduce quota use."])
        verify_metric = "daily_tokens"

    if cons.get("alert_pace_ratio") is not None or unit in ("limit hits", "%"):
        title = "High observed quota use"
    else:
        title = "Elevated daily token volume"
    culprit = {
        "root_cause": root_cause,
        "drivers": ", ".join(drivers) if drivers else None,
        "total_tokens_per_day": round(cons["tokens_per_day"]) if cons.get("tokens_per_day") is not None else None,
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
    note = {
        "harness_related": "Harness signals coincided with elevated use. Test one change before assigning a cause.",
        "mixed": "Higher activity and harness signals coincided. A controlled comparison can test their effects.",
        "workload_driven": "Higher activity coincided with this alert. Compare tokens per turn and per call.",
    }.get(root_cause, "Compare token volume, activity and quota use over the same window to test possible causes.")
    verify = _verify(provider, verify_metric, tomorrow, earliest)
    if verify_metric == COLD_P50:
        note += " Compare one fresh first turn before and after the change."
    extra = [{"block_reason": reason, "count": count} for reason, count in reasons.items()] if "retry_churn" in drivers else []
    finding = Finding(
        "usage-pace", severity, provider, title, observed, threshold, unit, denom,
        [culprit, *extra],
        [lever], SAFETY if lever.disables_config else None, verify, note,
        thr_src, thr_intent,
    )
    return impact, finding


def _verify(provider: str, metric: str, tomorrow: str, earliest: str) -> Verify:
    if metric in (COLD_P50, "daily_tokens"):
        window = "1h" if metric == COLD_P50 else "7d"
        return Verify(metric, f"harness-doctor doctor --window {window} --providers {provider}", None)
    command = f"harness-doctor delta --at {tomorrow} --days 7 --providers {provider} --metric {metric}"
    return Verify(metric, command, earliest)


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
        errors, reasons = _provider_errors(sessions)
        breakdown = snapshot.get("cold_start_breakdown", {}).get(provider, {})
        for check in _checks(row, sessions, CONFIG[provider], prov_inv, shared, breakdown, errors, reasons,
                              provider):
            key, title, observed, unit, denominator, culprits, lever, metric, note = check
            resolved_thr, thr_src, thr_intent = resolve_threshold(thresholds, provider, metric)
            if resolved_thr is None:
                continue
            threshold = resolved_thr
            minimum = 1 if thr_src == "user" else 10 if key in ("agent-env", "avg-context") else 5
            if thr_src != "user" and (key == "agent-env" and row.get("agent_or_env_errors", 0) < 3
                                      or key == "hook-denials" and row["hook_denials"] < 3):
                continue
            if denominator < minimum or observed is None or observed < threshold:
                continue
            magnitude = observed / threshold
            severity = "high" if magnitude >= 2 and denominator >= 20 else "medium"
            verify = _verify(provider, metric, tomorrow.isoformat(), earliest)
            if metric == COLD_P50:
                note += " Compare one fresh first turn before and after the change."
            finding = Finding(key, severity, provider, title, observed, threshold, unit, denominator, culprits,
                              [lever], SAFETY if lever.disables_config else None, verify, note, thr_src, thr_intent)
            impact = magnitude * min(denominator, 100) / 100
            strongest[key, provider] = impact, finding
        pace = _pace_finding(provider, row, consumption["by_provider"].get(provider, {}),
                             CONFIG[provider], prov_inv, shared, tomorrow.isoformat(), earliest, thresholds, reasons)
        if pace is not None:
            strongest["usage-pace", provider] = pace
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
    return {
        key: (round(row[key]) if key.endswith(("_tokens", "_per_tool")) else round(row[key], 6))
        if isinstance(row[key], float) else row[key]
        for key in SUMMARY_FIELDS
    }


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
    coverage = snapshot["coverage"]
    omitted = []

    def mark(field: str) -> None:
        if field not in omitted:
            omitted.append(field)
    if consumption is None:
        consumption = evaluate_consumption(snapshot, None)
    compact_cons = {
        "calibrated": consumption["calibrated"],
        **({"stale_profile": True} if consumption.get("stale_profile") else {}),
        "by_provider": {
            p: {
                "non_cache_per_day": round(row["non_cache_tokens_per_day"]) if row.get("non_cache_tokens_per_day") is not None else None,
                "total_per_day": round(row["tokens_per_day"]) if row.get("tokens_per_day") is not None else None,
                "burn_vs_baseline": row.get("burn_vs_baseline"),
                **({"volume_vs_baseline": row["volume_vs_baseline"]} if row.get("volume_vs_baseline") is not None else {}),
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
    inventory = snapshot["cold_start_inventory"]

    def limit_names(group: dict, limit: int) -> dict:
        result = {}
        for key, value in group.items():
            if isinstance(value, dict):
                result[key] = limit_names(value, limit)
            elif key != "names":
                result[key] = value
            else:
                if len(value) > limit:
                    mark("inventory.names")
                if limit:
                    result[key] = value[:limit]
        return result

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
        "inventory": limit_names(inventory, 12) if snapshot["privacy"]["mode"] == "local_labels" else inventory,
        "top_threads": threads.copy(),
        "findings": [finding.as_dict() for finding in findings],
        "recovery": recovery,
    }
    cuts = suggest_cuts(snapshot)
    if cuts:
        diagnosis["suggestions"] = cuts
    for key in ("local_sessions", "calibration_notes"):
        if snapshot.get(key):
            diagnosis[key] = snapshot[key].copy()
    if expanded:
        errors = snapshot["error_attribution"]
        diagnosis["error_attribution"] = {
            "by_category": errors["by_category"], "by_bucket": errors["by_bucket"],
            "friction_by_category": errors["friction_by_category"], "top_block_reasons": errors["top_block_reasons"],
            "api_errors": snapshot["overall"]["api_errors"],
            "codex_tool_errors": snapshot["by_provider"].get("codex", {}).get("tool_errors", 0),
            "inner_nonzero_process_exits": errors["inner_nonzero_process_exits"],
            "inner_nonzero_by_wrapper": errors["inner_nonzero_by_wrapper"],
            "wrappers_with_nonzero_process_exits": errors["wrappers_with_nonzero_process_exits"],
            **({key: (round(val, 6) if isinstance(val := snapshot["by_provider"]["claude-code"][key], float) else val)
                for key in ("hook_runs", "hook_denials", "hook_denial_observations", "hook_denial_rate",
                            "hook_denial_basis", "stop_hook_runs", "stop_hook_denials")
                if key in snapshot["by_provider"]["claude-code"]}
               if "claude-code" in snapshot["by_provider"] else {}),
            "by_tool": errors["by_tool"].copy(), "other_tool_errors": 0,
            "top_error_sessions": [
                {
                    "provider": row["provider"],
                    "session_hash": row["session_hash"],
                    "tool_errors": row["tool_errors"],
                    "friction_errors": row["friction_errors"],
                    "hook_denials": row["hook_denials"],
                    "api_errors": row["api_errors"],
                    **({"top_category": next(iter(row["error_categories"]))} if row.get("error_categories") else {}),
                }
                for row in errors["top_error_sessions"]
            ],
        }

    def encode() -> str:
        if omitted:
            diagnosis["omitted"] = omitted
        return json.dumps(diagnosis, ensure_ascii=True, separators=(",", ":"), allow_nan=False) + "\n"

    def size(text: str) -> int:
        # ensure_ascii makes each character one UTF-8 byte; Windows text stdout writes each newline as CRLF.
        return len(text) + text.count("\n")

    def over_budget() -> bool:
        return size(encode()) >= DIAGNOSIS_LIMIT

    name_limit = 12 if snapshot["privacy"]["mode"] == "local_labels" else 0
    while name_limit and over_budget():
        name_limit //= 2
        diagnosis["inventory"] = limit_names(inventory, name_limit)

    if over_budget() and diagnosis.pop("calibration_notes", None):
        mark("calibration_notes")
    if over_budget():
        keep = {"status", "unreadable_files", "parse_warnings", "invalid_timestamps"}
        diagnosis["coverage"] = {
            name: {key: value for key, value in row.items() if key in keep and (value or key == "status")}
            for name, row in coverage.items()
        }
        if diagnosis["coverage"] != coverage:
            mark("coverage")

    if expanded:
        attribution = diagnosis["error_attribution"]
        if len(attribution["top_error_sessions"]) > 3 and over_budget():
            del attribution["top_error_sessions"][3:]
            mark("error_attribution.top_error_sessions")
        if len(attribution["by_tool"]) > 8 and over_budget():
            tools = list(attribution["by_tool"].items())
            attribution["by_tool"] = dict(tools[:8])
            attribution["other_tool_errors"] = sum(count for _, count in tools[8:])
            mark("error_attribution.by_tool")
        while len(attribution["top_error_sessions"]) > 1 and over_budget():
            attribution["top_error_sessions"].pop()
            mark("error_attribution.top_error_sessions")
        while len(attribution["by_tool"]) > 5 and over_budget():
            attribution["other_tool_errors"] += attribution["by_tool"].popitem()[1]
            mark("error_attribution.by_tool")

    for field in ("local_sessions", "top_threads"):
        while len(diagnosis.get(field, [])) > 1 and over_budget():
            diagnosis[field].pop()
            mark(field)

    if diagnosis.get("suggestions") and over_budget():
        for item in diagnosis["suggestions"]:
            item.pop("safety", None)
        mark("suggestions.safety")
    while diagnosis.get("suggestions") and over_budget():
        diagnosis["suggestions"].pop()
        mark("suggestions")
    if "suggestions" in diagnosis and not diagnosis["suggestions"]:
        del diagnosis["suggestions"]

    # Keep measurements and verification commands when a finding's prose exceeds the budget.
    if over_budget() and diagnosis["findings"]:
        for finding in diagnosis["findings"]:
            finding.pop("evidence_note", None)
            for lever in finding["levers"]:
                lever.pop("steps", None)
        mark("findings.prose")
    for field in ("local_sessions", "top_threads"):
        while diagnosis.get(field) and over_budget():
            diagnosis[field].pop()
            mark(field)
    while len(diagnosis["findings"]) > 1 and over_budget():
        diagnosis["findings"].pop()
        mark("findings")

    if expanded:
        while len(attribution["by_tool"]) > 1 and over_budget():
            attribution["other_tool_errors"] += attribution["by_tool"].popitem()[1]
            mark("error_attribution.by_tool")
    if over_budget() and diagnosis["findings"]:
        diagnosis["findings"].clear()
        mark("findings")
    if over_budget():
        diagnosis["inventory"] = {
            "by_provider": {name: {"observed_startup": row["observed_startup"]}
                            for name, row in inventory["by_provider"].items() if "observed_startup" in row}
        }
        mark("inventory")
    output = encode()
    if size(output) >= DIAGNOSIS_LIMIT:
        raise ValueError("Diagnosis exceeds its output budget")
    return output
