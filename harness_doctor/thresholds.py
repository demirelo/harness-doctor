"""Personal thresholds, calibration baselines, and consumption signals."""

from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from pathlib import Path

from . import METRIC_DEFINITIONS_VERSION
from .adapters import ALL_PROVIDER_NAMES
from .metrics import active_utc_days, consumption_rates
from .privacy import THRESHOLDS_SCHEMA, state_dir

COLD_P50 = "main_cold_start_p50_context_tokens"
LEGACY_COLD = "main_cold_start_avg_context_tokens"
CONSUMPTION_SIGNALS = {
    "harness_related": "harness signals",
    "mixed": "activity and harness signals",
    "workload_driven": "activity signal",
}

METRIC_SPECS = {
    COLD_P50: {"default": 45_000.0, "unit": "tokens", "kind": "tokens"},
    LEGACY_COLD: {"default": 45_000.0, "unit": "tokens", "kind": "tokens"},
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
    "cold_start": COLD_P50,
    LEGACY_COLD: COLD_P50,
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
    COLD_P50,
    "cache_read_per_tool",
    "friction_rate",
    "agent_or_env_rate",
    "strained_thread_rate",
)
BASELINE_KEYS = frozenset((*BASELINE_FIELDS, "active_day_max_non_cache", "active_day_max_total",
                           "subagent_turn_share", "compaction_rate"))
WINDOW_KEYS = {"label": str, "since_utc": str, "until_utc": str, "duration_hours": (int, float),
               "active_days": (int, float)}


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
        if rule.get("source") in ("calibrated", "user"):
            cleaned[metric]["source"] = rule["source"]
    return cleaned


def _validate_baseline_map(raw: object) -> dict[str, float]:
    if not isinstance(raw, dict):
        raise ValueError("Invalid baseline block.")
    cleaned = {}
    for key, value in raw.items():
        if key in BASELINE_KEYS and value is not None:
            if not _valid_number(value, allow_zero=True):
                raise ValueError("Invalid baseline value.")
            cleaned[key] = float(value)
    return cleaned


def _validate_window(raw: object) -> dict | None:
    if not isinstance(raw, dict):
        return None
    return {key: value for key, value in raw.items()
            if key in WINDOW_KEYS and isinstance(value, WINDOW_KEYS[key]) and not isinstance(value, bool)} or None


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
        "metric_definitions_version": (
            document.get("metric_definitions_version")
            if isinstance(document.get("metric_definitions_version"), str)
            else None
        ),
        "updated_at": document.get("updated_at") if isinstance(document.get("updated_at"), str) else None,
        "calibrated_window": _validate_window(document.get("calibrated_window")),
        "thresholds": {"global": global_rules, "by_provider": by_provider},
        "baseline": baseline,
    }


def is_stale_profile(profile: dict | None) -> bool:
    """Return True when a loaded profile came from an older metric definition version."""
    return bool(profile is not None and profile.get("metric_definitions_version") != METRIC_DEFINITIONS_VERSION)


def resolve_threshold(profile: dict | None, provider: str, metric: str) -> tuple[float | None, str, str]:
    """Resolve effective threshold `(value, source, intent)` for `(provider, metric)`."""
    if profile is not None:
        stale = is_stale_profile(profile)
        has_cal_window = bool(profile.get("calibrated_window"))
        thresholds = profile["thresholds"]
        entries = []
        for scope in (thresholds["by_provider"].get(provider, {}), thresholds["global"]):
            entry = scope.get(metric)
            legacy = False
            if entry is None and metric == COLD_P50:
                entry = scope.get(LEGACY_COLD)
                legacy = entry is not None
            if entry is None:
                continue
            if stale:
                explicit_user = entry.get("source") == "user" or (entry.get("source") is None and not has_cal_window)
                if not explicit_user or (legacy and entry.get("source") != "user"):
                    continue
            entries.append(entry)
        entries.sort(key=lambda entry: entry.get("source") == "calibrated")
        if entries:
            entry = entries[0]
            if entry["intent"] == "disabled" or entry["value"] is None:
                return None, "user", "disabled"
            return float(entry["value"]), entry.get("source", "user"), entry["intent"]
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
        "metric_definitions_version": METRIC_DEFINITIONS_VERSION,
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
        "metric_definitions_version": profile.get("metric_definitions_version"),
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
        rule = {"value": value, "intent": intent, "source": "user"}
        if provider is None:
            updated["thresholds"]["global"][metric] = rule
        else:
            updated["thresholds"]["by_provider"].setdefault(provider, {})[metric] = rule
    return updated


def _extract_baseline(summary: dict, cons_summary: dict, active: list[tuple[dict, float]]) -> dict[str, float]:
    merged = {**summary, **cons_summary}
    merged["subagent_turn_share"] = cons_summary.get("subagent_turn_share")
    if active:
        merged.update(consumption_rates([day for day, _ in active], sum(fraction for _, fraction in active)))
        turns = sum(day["turns"] for day, _ in active)
        merged.update({
            "active_day_max_non_cache": max(day.get("non_cache_tokens_sum", 0) / fraction for day, fraction in active),
            "active_day_max_total": max(day.get("total_tokens_sum", 0) / fraction for day, fraction in active),
            "subagent_turn_share": sum(day.get("subagent_turns", 0) for day, _ in active) / turns,
            "compaction_rate": sum(day.get("compactions", 0) for day, _ in active) / turns,
        })
    return {field: round(float(merged[field]), 6) for field in sorted(BASELINE_KEYS)
            if _valid_number(merged.get(field), allow_zero=True)}


def calibrate_profile(snapshot: dict, existing: dict | None = None) -> tuple[dict, list[str]]:
    """Record active-day baselines and cap automatic guardrails at built-in defaults."""
    profile = _clone_profile(existing)
    if is_stale_profile(existing):
        had_cal_window = bool((existing or {}).get("calibrated_window"))
        for rule_map in (profile["thresholds"]["global"], *profile["thresholds"]["by_provider"].values()):
            stale_keys = [
                key for key, entry in rule_map.items()
                if entry.get("source") == "calibrated"
                or (entry.get("source") is None and had_cal_window)
                or (key == LEGACY_COLD and entry.get("source") != "user")
            ]
            for key in stale_keys:
                del rule_map[key]
    profile["metric_definitions_version"] = METRIC_DEFINITIONS_VERSION
    win = snapshot["window"]
    profile["calibrated_window"] = {
        "label": win["label"],
        "duration_hours": round(float(win["duration_hours"]), 2),
        "since_utc": win["since_utc"],
        "until_utc": win["until_utc"],
    }
    consumption = snapshot.get("consumption", {})
    daily = snapshot.get("daily", {})
    since, until = (datetime.fromisoformat(win[key].replace("Z", "+00:00")).timestamp()
                    for key in ("since_utc", "until_utc"))
    profile["baseline"]["overall"] = _extract_baseline(
        snapshot["overall"], consumption.get("overall", {}),
        active_utc_days(daily.get("overall", {}), since, until),
    )
    notes = []
    if win["duration_hours"] < 120:
        notes.append(f"Calibrated on a {win['label']} window. Use 7d to sample more workdays.")
    for provider, row in snapshot["by_provider"].items():
        cons = consumption.get("by_provider", {}).get(provider, {})
        if not (row.get("turns") or row.get("completed_tool_calls")):
            continue
        profile["baseline"]["by_provider"][provider] = _extract_baseline(
            row, cons, active_utc_days(daily.get("by_provider", {}).get(provider, {}), since, until),
        )
        sufficient = row.get("turns", 0) >= 20 or row.get("completed_tool_calls", 0) >= 20
        if not sufficient:
            notes.append(f"{provider} has low volume. Calibration needs at least 20 turns or completed calls to tighten guardrails.")
        rules = profile["thresholds"]["by_provider"].setdefault(provider, {})
        for metric in (COLD_P50, "cache_read_per_tool", "avg_context_tokens",
                       "friction_rate", "agent_or_env_rate", "strained_thread_rate"):
            existing_rule = rules.get(metric) or (rules.get(LEGACY_COLD, {}) if metric == COLD_P50 else {})
            if existing_rule.get("intent") in ("target", "disabled") or existing_rule.get("source") == "user":
                continue
            observed = row.get(metric)
            spec = METRIC_SPECS[metric]
            if not _valid_number(observed, allow_zero=spec["kind"] == "rate"):
                continue
            default = spec["default"]
            if observed > default:
                reference = f"{default:.2%}" if spec["kind"] == "rate" else f"{default:,.0f}"
                notes.append(f"{provider}.{metric} exceeds the built-in guardrail of {reference}. "
                             f"To accept this level, use --set {provider}.{metric}={observed:g}:guardrail.")
            if spec["kind"] == "rate":
                guard = round(min(.50, max(observed * 1.5, observed + .015)), 4)
            else:
                guard = max(1, round(observed * 1.25))
            rules[metric] = {"value": min(default, guard) if sufficient else default,
                             "intent": "guardrail", "source": "calibrated"}
    return profile, notes


def _ratio_or_none(current: object, base: object) -> float | None:
    if (
        isinstance(current, (int, float)) and not isinstance(current, bool)
        and isinstance(base, (int, float)) and not isinstance(base, bool) and base > 0
    ):
        return round(float(current) / float(base), 2)
    return None


def evaluate_consumption(snapshot: dict, profile: dict | None) -> dict:
    """Assess quota and token pace and flag patterns worth checking."""
    consumption = snapshot.get("consumption") or {}
    by_provider_cons = consumption.get("by_provider") or {}
    overall_cons = consumption.get("overall") or {}
    stale = is_stale_profile(profile)
    baseline = {} if stale else ((profile or {}).get("baseline") or {})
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
        slots = list((quota or {}).get("slots", {}).values())
        if quota and not slots:
            slots = [{"used_percent": quota.get("max_used_percent"), "pace_ratio": quota.get("max_pace_ratio")}]
        quota_pace = max((slot["pace_ratio"] for slot in slots if (slot.get("used_percent") or 0) >= 15
                          and slot.get("pace_ratio") is not None), default=None)
        quota_used = quota.get("max_used_percent") if quota else None
        limit_hits = quota.get("limit_hits", 0) if quota else 0

        pace_thr, pace_src, pace_intent = resolve_threshold(profile, provider, "quota_pace_ratio")
        burn_thr, burn_src, burn_intent = resolve_threshold(profile, provider, "burn_vs_baseline_ratio")
        daily_nc_thr, _, _ = resolve_threshold(profile, provider, "daily_non_cache_tokens")
        daily_tot_thr, _, _ = resolve_threshold(profile, provider, "daily_total_tokens")

        active_sample = (row.get("turns", 0) + row.get("completed_tool_calls", 0)) >= (1 if burn_src == "user" else 10)
        burn_alerts = [
            current / base[mean] for current, ratio, mean, peak in (
                (non_cache_day, nc_ratio, "non_cache_tokens_per_day", "active_day_max_non_cache"),
                (total_day, tot_ratio, "tokens_per_day", "active_day_max_total"),
            )
            if active_sample and burn_thr is not None and ratio is not None and current / base[mean] > burn_thr
            and (peak not in base or current > base[peak])
        ]
        alert_burn = max(burn_alerts, default=None)
        pace_alert = pace_thr is not None and quota_pace is not None and quota_pace >= pace_thr
        budget_breach = bool(
            limit_hits
            or (quota_used is not None and quota_used >= 95.0)
            or (daily_nc_thr is not None and non_cache_day is not None and non_cache_day >= daily_nc_thr)
            or (daily_tot_thr is not None and total_day is not None and total_day >= daily_tot_thr)
            or (pace_intent == "target" and pace_alert)
            or (burn_intent == "target" and alert_burn is not None)
        )
        fast = budget_breach or pace_alert or (quota_used is not None and quota_used >= 80.0) or alert_burn is not None
        status = "budget_exceeded" if budget_breach else "fast" if fast else "normal"

        drivers: list[str] = []
        root_cause: str | None = None
        workload_spike = volume_ratio is not None and volume_ratio >= 1.35
        stable_unit_burn = workload_spike and burn_ratio is not None and burn_ratio <= volume_ratio * 1.05
        if status != "normal" and stable_unit_burn:
            root_cause = "workload_driven"
        elif status != "normal":
            cold_thr, _, _ = resolve_threshold(profile, provider, COLD_P50)
            cache_thr, _, _ = resolve_threshold(profile, provider, "cache_read_per_tool")
            ctx_thr, _, _ = resolve_threshold(profile, provider, "avg_context_tokens")
            fric_thr, _, _ = resolve_threshold(profile, provider, "friction_rate")
            env_thr, _, _ = resolve_threshold(profile, provider, "agent_or_env_rate")

            obs_cold = row.get(COLD_P50)
            if row.get("main_cold_start_context_count", 0) >= 1 and obs_cold is not None and (
                (cold_thr is not None and obs_cold >= cold_thr)
                or (base.get(COLD_P50) and obs_cold >= base[COLD_P50] * 1.25)
            ):
                drivers.append("cold_start_bloat")

            obs_cache = row.get("cache_read_per_tool")
            obs_ctx = row.get("avg_context_tokens")
            compactions = row.get("compactions", 0)
            if (
                (obs_cache is not None and ((cache_thr is not None and obs_cache >= cache_thr)
                                            or (base.get("cache_read_per_tool") and obs_cache >= base["cache_read_per_tool"] * 1.25)))
                or (obs_ctx is not None and ((ctx_thr is not None and obs_ctx >= ctx_thr)
                                             or (base.get("avg_context_tokens") and obs_ctx >= base["avg_context_tokens"] * 1.25)))
                or compactions >= 3 and compactions / max(row.get("turns", 0), 1) >= .02
            ):
                drivers.append("context_cache_thrash")

            obs_fric = row.get("friction_rate")
            obs_env = row.get("agent_or_env_rate")
            err_total = row.get("friction_errors", 0) + row.get("agent_or_env_errors", 0)
            if err_total >= 3 and row.get("completed_tool_calls", 0) >= 5 and (
                (fric_thr is not None and obs_fric is not None and obs_fric >= fric_thr)
                or (env_thr is not None and obs_env is not None and obs_env >= env_thr)
                or (err_total >= 5 and (
                    (base.get("friction_rate") and obs_fric is not None and obs_fric >= base["friction_rate"] * 1.5)
                    or (base.get("agent_or_env_rate") and obs_env is not None and obs_env >= base["agent_or_env_rate"] * 1.5)
                ))
            ):
                drivers.append("retry_churn")

            sub_share = cons.get("subagent_turn_share")
            base_share = base.get("subagent_turn_share")
            if (base_share is not None and sub_share is not None and sub_share >= .45
                    and sub_share >= base_share + .15 and row.get("subagent_cold_start_count", 0) >= 10):
                drivers.append("subagent_fanout")

            if drivers and workload_spike:
                root_cause = "mixed"
            elif drivers:
                root_cause = "harness_related"
            elif workload_spike:
                root_cause = "workload_driven"

        evaluated[provider] = {
            **cons,
            "status": status,
            "root_cause": root_cause,
            "drivers": drivers,
            "burn_vs_baseline": burn_ratio,
            "non_cache_vs_baseline": nc_ratio,
            "total_vs_baseline": tot_ratio,
            "volume_vs_baseline": volume_ratio,
            "pace_threshold": pace_thr,
            "alert_pace_ratio": quota_pace if pace_alert else None,
            "alert_burn_ratio": alert_burn,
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
        "stale_profile": stale,
        "overall": {
            **overall_cons,
            "burn_vs_baseline": overall_burn,
            "volume_vs_baseline": overall_vol,
        },
        "by_provider": evaluated,
    }
