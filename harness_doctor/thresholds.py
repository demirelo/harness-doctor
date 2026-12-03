"""Personal thresholds, calibration baselines, and consumption root-cause analysis."""

from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from pathlib import Path

from .adapters import ALL_PROVIDER_NAMES
from .privacy import THRESHOLDS_SCHEMA, state_dir

METRIC_SPECS = {
    "main_cold_start_avg_context_tokens": {"default": 45_000.0, "unit": "tokens", "kind": "tokens"},
    "cache_read_per_tool": {"default": 100_000.0, "unit": "tokens/tool", "kind": "tokens"},
    "avg_context_tokens": {"default": 250_000.0, "unit": "tokens", "kind": "tokens"},
    "friction_rate": {"default": 0.08, "unit": "rate", "kind": "rate"},
    "agent_or_env_rate": {"default": 0.05, "unit": "rate", "kind": "rate"},
    "strained_thread_rate": {"default": 0.20, "unit": "rate", "kind": "rate"},
    "hook_latency_p50_ms": {"default": 250.0, "unit": "ms", "kind": "ms"},
    "hook_denial_rate": {"default": 0.03, "unit": "rate", "kind": "rate"},
    "quota_pace_ratio": {"default": 1.5, "unit": "x", "kind": "ratio"},
    "burn_vs_baseline_ratio": {"default": 1.5, "unit": "x", "kind": "ratio"},
    "daily_non_cache_tokens": {"default": None, "unit": "tokens/day", "kind": "tokens"},
    "daily_total_tokens": {"default": None, "unit": "tokens/day", "kind": "tokens"},
}

METRIC_ALIASES = {
    "cold_start": "main_cold_start_avg_context_tokens",
    "cache_per_tool": "cache_read_per_tool",
    "avg_context": "avg_context_tokens",
    "friction": "friction_rate",
    "agent_env": "agent_or_env_rate",
    "strained": "strained_thread_rate",
    "hook_latency": "hook_latency_p50_ms",
    "hook_denials": "hook_denial_rate",
    "quota_pace": "quota_pace_ratio",
    "burn_ratio": "burn_vs_baseline_ratio",
    "daily_non_cache": "daily_non_cache_tokens",
    "daily_tokens": "daily_total_tokens",
}

BASELINE_FIELDS = (
    "tokens_per_day",
    "non_cache_tokens_per_day",
    "cache_read_tokens_per_day",
    "turns_per_day",
    "calls_per_day",
    "avg_context_tokens",
    "main_cold_start_avg_context_tokens",
    "cache_read_per_tool",
    "friction_rate",
    "agent_or_env_rate",
    "strained_thread_rate",
)


def default_thresholds_path() -> Path:
    """Return the default private thresholds config file path."""
    return state_dir() / "thresholds.json"


def _valid_number(value: object, *, allow_zero: bool = False, max_value: float | None = None) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return False
    if value < 0 or (not allow_zero and value == 0):
        return False
    return max_value is None or value <= max_value


def _validate_rule_map(entries: object) -> dict[str, dict]:
    if not isinstance(entries, dict):
        raise ValueError("Invalid thresholds rules.")
    cleaned = {}
    for metric, rule in entries.items():
        if metric not in METRIC_SPECS or not isinstance(rule, dict):
            raise ValueError("Invalid thresholds rule entry.")
        intent = rule.get("intent")
        value = rule.get("value")
        if intent not in ("target", "guardrail", "disabled"):
            raise ValueError("Invalid threshold intent.")
        if intent == "disabled" or value is None:
            if value is not None or intent != "disabled":
                raise ValueError("Disabled threshold must set value null.")
            cleaned[metric] = {"value": None, "intent": "disabled"}
            continue
        ceiling = 1.0 if METRIC_SPECS[metric]["kind"] == "rate" else None
        if not _valid_number(value, max_value=ceiling):
            raise ValueError("Invalid threshold numeric value.")
        cleaned[metric] = {"value": float(value), "intent": intent}
    return cleaned


def _validate_baseline_map(raw: object) -> dict[str, float]:
    if not isinstance(raw, dict):
        raise ValueError("Invalid baseline block.")
    cleaned = {}
    for key, value in raw.items():
        if isinstance(key, str) and value is not None:
            if not _valid_number(value, allow_zero=True):
                raise ValueError("Invalid baseline value.")
            cleaned[key] = float(value)
    return cleaned


def load_thresholds(path: Path | None = None, *, explicit: bool = False) -> dict | None:
    """Load and validate a strict Harness Doctor thresholds profile."""
    target = path if path is not None else default_thresholds_path()
    if not target.exists() and not target.is_symlink():
        if explicit:
            raise ValueError("Thresholds file not found.")
        return None
    try:
        document = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError, RecursionError):
        raise ValueError("Invalid thresholds file. Recreate it with --calibrate or --set.") from None
    if (
        not isinstance(document, dict)
        or document.get("schema") != THRESHOLDS_SCHEMA
        or document.get("mode") != "strict"
        or not isinstance(thresholds := document.get("thresholds"), dict)
    ):
        raise ValueError("Invalid thresholds file. Recreate it with --calibrate or --set.")
    global_rules = _validate_rule_map(thresholds.get("global", {}))
    raw_providers = thresholds.get("by_provider", {})
    if not isinstance(raw_providers, dict) or any(p not in ALL_PROVIDER_NAMES for p in raw_providers):
        raise ValueError("Invalid thresholds provider block.")
    by_provider = {provider: _validate_rule_map(rules) for provider, rules in raw_providers.items()}
    raw_baseline = document.get("baseline", {})
    if not isinstance(raw_baseline, dict):
        raise ValueError("Invalid baseline block.")
    raw_base_prov = raw_baseline.get("by_provider", {})
    if not isinstance(raw_base_prov, dict) or any(p not in ALL_PROVIDER_NAMES for p in raw_base_prov):
        raise ValueError("Invalid baseline provider block.")
    baseline = {
        "overall": _validate_baseline_map(raw_baseline.get("overall", {})),
        "by_provider": {p: _validate_baseline_map(vals) for p, vals in raw_base_prov.items()},
    }
    return {
        "schema": THRESHOLDS_SCHEMA,
        "mode": "strict",
        "updated_at": document.get("updated_at") if isinstance(document.get("updated_at"), str) else None,
        "calibrated_window": document.get("calibrated_window") if isinstance(document.get("calibrated_window"), dict) else None,
        "thresholds": {"global": global_rules, "by_provider": by_provider},
        "baseline": baseline,
    }


def resolve_threshold(profile: dict | None, provider: str, metric: str) -> tuple[float | None, str, str]:
    """Resolve effective threshold `(value, source, intent)` for `(provider, metric)`."""
    if profile is not None:
        thresholds = profile["thresholds"]
        for scope in (thresholds["by_provider"].get(provider, {}), thresholds["global"]):
            if metric in scope:
                entry = scope[metric]
                if entry["intent"] == "disabled" or entry["value"] is None:
                    return None, "user", "disabled"
                return float(entry["value"]), "user", entry["intent"]
    return METRIC_SPECS[metric]["default"], "default", "default"


def parse_override(spec: str, providers: tuple[str, ...] = ALL_PROVIDER_NAMES) -> tuple[str | None, str, float | None, str]:
    """Parse `[provider.]metric=value[:target|guardrail]|off` cleanly."""
    if "=" not in spec:
        raise ValueError("Use [provider.]metric=value[:target|guardrail] or metric=off.")
    left, right = spec.split("=", 1)
    if not left or not right:
        raise ValueError("Use [provider.]metric=value[:target|guardrail] or metric=off.")
    if "." in left:
        provider, metric_raw = left.split(".", 1)
        if provider not in providers:
            raise ValueError("Choose providers from claude-code, codex, antigravity.")
    else:
        provider, metric_raw = None, left
    metric = METRIC_ALIASES.get(metric_raw, metric_raw)
    if metric not in METRIC_SPECS:
        raise ValueError("Unknown threshold metric. Run harness-doctor doctor --help for options.")
    if right.lower() == "off":
        return provider, metric, None, "disabled"
    if ":" in right:
        value_raw, intent = right.split(":", 1)
        if intent not in ("target", "guardrail"):
            raise ValueError("Use :target or :guardrail for threshold intent.")
    else:
        value_raw, intent = right, "target"
    kind = METRIC_SPECS[metric]["kind"]
    try:
        if kind == "rate" and value_raw.endswith("%"):
            value = float(value_raw[:-1]) / 100.0
        else:
            value = float(value_raw)
    except ValueError:
        raise ValueError("Threshold value must be a positive number or off.") from None
    ceiling = 1.0 if kind == "rate" else None
    if not _valid_number(value, max_value=ceiling):
        raise ValueError("Threshold value is out of valid range.")
    return provider, metric, value, intent


def _empty_profile() -> dict:
    return {
        "schema": THRESHOLDS_SCHEMA,
        "mode": "strict",
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "calibrated_window": None,
        "thresholds": {"global": {}, "by_provider": {}},
        "baseline": {"overall": {}, "by_provider": {}},
    }


def _clone_profile(profile: dict | None) -> dict:
    if profile is None:
        return _empty_profile()
    return {
        "schema": THRESHOLDS_SCHEMA,
        "mode": "strict",
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "calibrated_window": dict(profile["calibrated_window"]) if profile.get("calibrated_window") else None,
        "thresholds": {
            "global": {k: dict(v) for k, v in profile["thresholds"]["global"].items()},
            "by_provider": {p: {k: dict(v) for k, v in m.items()} for p, m in profile["thresholds"]["by_provider"].items()},
        },
        "baseline": {
            "overall": dict(profile["baseline"]["overall"]),
            "by_provider": {p: dict(m) for p, m in profile["baseline"]["by_provider"].items()},
        },
    }


def apply_overrides(profile: dict | None, overrides: list[tuple[str | None, str, float | None, str]]) -> dict:
    """Apply parsed threshold overrides onto a profile without discarding existing baselines."""
    updated = _clone_profile(profile)
    for provider, metric, value, intent in overrides:
        rule = {"value": value, "intent": intent}
        if provider is None:
            updated["thresholds"]["global"][metric] = rule
        else:
            updated["thresholds"]["by_provider"].setdefault(provider, {})[metric] = rule
    return updated


def _extract_baseline(summary: dict, cons_summary: dict) -> dict[str, float]:
    merged = {**summary, **cons_summary}
    return {
        field: round(float(merged[field]), 6)
        for field in BASELINE_FIELDS
        if isinstance(merged.get(field), (int, float)) and not isinstance(merged.get(field), bool)
        and math.isfinite(float(merged[field]))
    }


def calibrate_profile(snapshot: dict, existing: dict | None = None) -> tuple[dict, list[str]]:
    """Record personal baseline rates and guardrail thresholds from a scanned snapshot."""
    profile = _clone_profile(existing)
    win = snapshot["window"]
    profile["calibrated_window"] = {
        "label": win["label"],
        "duration_hours": round(float(win["duration_hours"]), 2),
        "since_utc": win["since_utc"],
        "until_utc": win["until_utc"],
    }
    consumption = snapshot.get("consumption", {})
    profile["baseline"]["overall"] = _extract_baseline(snapshot["overall"], consumption.get("overall", {}))
    notes: list[str] = []
    if win["duration_hours"] < 120:
        notes.append(f"Calibrated on a {win['label']} window; 7d gives a steadier baseline across workdays.")
    for provider, row in snapshot["by_provider"].items():
        cons = consumption.get("by_provider", {}).get(provider, {})
        if not (row.get("turns") or row.get("completed_tool_calls")):
            continue
        profile["baseline"]["by_provider"][provider] = _extract_baseline(row, cons)
        if row.get("turns", 0) < 20 and row.get("completed_tool_calls", 0) < 20:
            notes.append(f"{provider}: low volume ({row.get('turns', 0)} turns); keeping default thresholds until >= 20 observations.")
            continue
        rules = profile["thresholds"]["by_provider"].setdefault(provider, {})
        for metric in ("main_cold_start_avg_context_tokens", "cache_read_per_tool", "avg_context_tokens"):
            observed = row.get(metric)
            if not isinstance(observed, (int, float)) or observed <= 0:
                continue
            default = METRIC_SPECS[metric]["default"]
            if observed > default:
                notes.append(
                    f"{provider}.{metric} ({round(observed):,}) is above built-in reference ({round(default):,}); "
                    f"use --set {provider}.{metric}=<target>:target to tighten it."
                )
            if rules.get(metric, {}).get("intent") in ("target", "disabled"):
                continue
            rules[metric] = {"value": float(round(observed * 1.25)), "intent": "guardrail"}
        for metric in ("friction_rate", "agent_or_env_rate", "strained_thread_rate"):
            observed = row.get(metric)
            if not isinstance(observed, (int, float)) or observed < 0:
                continue
            default = METRIC_SPECS[metric]["default"]
            if observed > default:
                notes.append(
                    f"{provider}.{metric} ({observed:.2%}) is above built-in reference ({default:.2%}); "
                    f"use --set {provider}.{metric}=<target>:target to tighten it."
                )
            if rules.get(metric, {}).get("intent") in ("target", "disabled"):
                continue
            guard = min(0.50, max(observed * 1.5, observed + 0.015))
            if observed < default:
                guard = min(guard, default)
            rules[metric] = {"value": round(guard, 4), "intent": "guardrail"}
    global_rules = profile["thresholds"]["global"]
    for metric in ("quota_pace_ratio", "burn_vs_baseline_ratio"):
        global_rules.setdefault(metric, {"value": METRIC_SPECS[metric]["default"], "intent": "guardrail"})
    return profile, notes


def _ratio_or_none(current: object, base: object) -> float | None:
    if (
        isinstance(current, (int, float)) and not isinstance(current, bool)
        and isinstance(base, (int, float)) and not isinstance(base, bool) and base > 0
    ):
        return round(float(current) / float(base), 2)
    return None


def evaluate_consumption(snapshot: dict, profile: dict | None) -> dict:
    """Assess consumption pace vs personal baseline/quota and attribute fast burn causes."""
    consumption = snapshot.get("consumption") or {}
    by_provider_cons = consumption.get("by_provider") or {}
    overall_cons = consumption.get("overall") or {}
    baseline = (profile or {}).get("baseline", {})
    base_by_prov = baseline.get("by_provider", {})
    calibrated = bool(base_by_prov or baseline.get("overall"))

    evaluated = {}
    for provider, row in snapshot["by_provider"].items():
        cons = by_provider_cons.get(provider, {})
        base = base_by_prov.get(provider, {})
        non_cache_day = cons.get("non_cache_tokens_per_day")
        total_day = cons.get("tokens_per_day")
        nc_ratio = _ratio_or_none(non_cache_day, base.get("non_cache_tokens_per_day"))
        tot_ratio = _ratio_or_none(total_day, base.get("tokens_per_day"))
        burn_ratios = [r for r in (nc_ratio, tot_ratio) if r is not None]
        burn_ratio = max(burn_ratios) if burn_ratios else None
        turns_ratio = _ratio_or_none(cons.get("turns_per_day"), base.get("turns_per_day")) if base.get("turns_per_day", 0) >= 5 else None
        calls_ratio = _ratio_or_none(cons.get("calls_per_day"), base.get("calls_per_day")) if base.get("calls_per_day", 0) >= 5 else None
        vol_ratios = [r for r in (turns_ratio, calls_ratio) if r is not None]
        volume_ratio = max(vol_ratios) if vol_ratios else None

        quota = cons.get("quota")
        quota_pace = quota.get("max_pace_ratio") if quota else None
        quota_used = quota.get("max_used_percent") if quota else None
        limit_hits = quota.get("limit_hits", 0) if quota else 0

        pace_thr, pace_src, pace_intent = resolve_threshold(profile, provider, "quota_pace_ratio")
        burn_thr, burn_src, burn_intent = resolve_threshold(profile, provider, "burn_vs_baseline_ratio")
        daily_nc_thr, _, _ = resolve_threshold(profile, provider, "daily_non_cache_tokens")
        daily_tot_thr, _, _ = resolve_threshold(profile, provider, "daily_total_tokens")

        active_sample = (row.get("turns", 0) + row.get("completed_tool_calls", 0)) >= 10
        budget_breach = bool(
            limit_hits
            or (quota_used is not None and quota_used >= 95.0)
            or (daily_nc_thr is not None and non_cache_day is not None and non_cache_day >= daily_nc_thr)
            or (daily_tot_thr is not None and total_day is not None and total_day >= daily_tot_thr)
            or (pace_intent == "target" and pace_thr is not None and quota_pace is not None and quota_pace >= pace_thr)
            or (burn_intent == "target" and active_sample and burn_thr is not None and burn_ratio is not None and burn_ratio >= burn_thr)
        )
        fast = budget_breach or bool(
            (pace_thr is not None and quota_pace is not None and quota_pace >= pace_thr)
            or (quota_used is not None and quota_used >= 80.0)
            or (active_sample and burn_thr is not None and burn_ratio is not None and burn_ratio >= burn_thr)
        )
        status = "budget_exceeded" if budget_breach else "fast" if fast else "normal"

        drivers: list[str] = []
        root_cause: str | None = None
        if status != "normal":
            cold_thr, _, _ = resolve_threshold(profile, provider, "main_cold_start_avg_context_tokens")
            cache_thr, _, _ = resolve_threshold(profile, provider, "cache_read_per_tool")
            ctx_thr, _, _ = resolve_threshold(profile, provider, "avg_context_tokens")
            fric_thr, _, _ = resolve_threshold(profile, provider, "friction_rate")
            env_thr, _, _ = resolve_threshold(profile, provider, "agent_or_env_rate")

            obs_cold = row.get("main_cold_start_avg_context_tokens")
            if obs_cold is not None and (
                (cold_thr is not None and obs_cold >= cold_thr)
                or (base.get("main_cold_start_avg_context_tokens") and obs_cold >= base["main_cold_start_avg_context_tokens"] * 1.25)
            ):
                drivers.append("cold_start_bloat")

            obs_cache = row.get("cache_read_per_tool")
            obs_ctx = row.get("avg_context_tokens")
            if (
                (obs_cache is not None and ((cache_thr is not None and obs_cache >= cache_thr)
                                            or (base.get("cache_read_per_tool") and obs_cache >= base["cache_read_per_tool"] * 1.25)))
                or (obs_ctx is not None and ((ctx_thr is not None and obs_ctx >= ctx_thr)
                                             or (base.get("avg_context_tokens") and obs_ctx >= base["avg_context_tokens"] * 1.25)))
                or row.get("compactions", 0) >= 3
            ):
                drivers.append("context_cache_thrash")

            obs_fric = row.get("friction_rate")
            obs_env = row.get("agent_or_env_rate")
            err_total = row.get("friction_errors", 0) + row.get("agent_or_env_errors", 0)
            if (
                (fric_thr is not None and obs_fric is not None and obs_fric >= fric_thr)
                or (env_thr is not None and obs_env is not None and obs_env >= env_thr)
                or (err_total >= 5 and (
                    (base.get("friction_rate") and obs_fric is not None and obs_fric >= base["friction_rate"] * 1.5)
                    or (base.get("agent_or_env_rate") and obs_env is not None and obs_env >= base["agent_or_env_rate"] * 1.5)
                ))
            ):
                drivers.append("retry_churn")

            sub_share = cons.get("subagent_turn_share")
            if sub_share is not None and sub_share >= 0.45 and row.get("subagent_cold_start_count", 0) >= 10:
                drivers.append("subagent_fanout")

            workload_spike = volume_ratio is not None and volume_ratio >= 1.35
            if drivers and workload_spike:
                root_cause = "mixed"
            elif drivers:
                root_cause = "harness_related"
            else:
                root_cause = "workload_driven"

        evaluated[provider] = {
            **cons,
            "status": status,
            "root_cause": root_cause,
            "drivers": drivers,
            "burn_vs_baseline": burn_ratio,
            "non_cache_vs_baseline": nc_ratio,
            "volume_vs_baseline": volume_ratio,
            "pace_threshold": pace_thr,
            "pace_threshold_source": pace_src,
            "burn_threshold": burn_thr,
            "burn_threshold_source": burn_src,
        }

    overall_base = baseline.get("overall", {})
    overall_burn = _ratio_or_none(overall_cons.get("non_cache_tokens_per_day"), overall_base.get("non_cache_tokens_per_day"))
    if overall_burn is None:
        overall_burn = _ratio_or_none(overall_cons.get("tokens_per_day"), overall_base.get("tokens_per_day"))
    overall_vol = _ratio_or_none(overall_cons.get("turns_per_day"), overall_base.get("turns_per_day"))
    return {
        "calibrated": calibrated,
        "overall": {
            **overall_cons,
            "burn_vs_baseline": overall_burn,
            "volume_vs_baseline": overall_vol,
        },
        "by_provider": evaluated,
    }
