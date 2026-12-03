"""Compare window snapshots with a baseline daily noise band."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path

from . import METRIC_DEFINITIONS_VERSION, SCHEMA_VERSION
from .adapters import ALL_PROVIDER_NAMES
from .metrics import utc


@dataclass(frozen=True, slots=True)
class Metric:
    name: str
    denominator: str
    kind: str = "relative"
    higher: bool = False
    duration_sensitive: bool = False


METRICS = (
    Metric("avg_context_tokens", "context_count"),
    Metric("p95_context_tokens", "context_count"),
    Metric("cold_start_avg_context_tokens", "cold_start_context_count"),
    Metric("cold_start_avg_cache_write_tokens", "cold_start_count"),
    Metric("main_cold_start_avg_context_tokens", "main_cold_start_context_count"),
    Metric("main_cold_start_p50_context_tokens", "main_cold_start_context_count"),
    Metric("main_cold_start_avg_cache_write_tokens", "main_cold_start_count"),
    Metric("cache_read_per_tool", "completed_tool_calls", duration_sensitive=True),
    Metric("cache_write_per_tool", "completed_tool_calls", duration_sensitive=True),
    Metric("cache_hit_ratio", "context_count", "rate", higher=True),
    Metric("tool_error_rate", "completed_tool_calls", "rate"),
    Metric("friction_rate", "completed_tool_calls", "rate"),
    Metric("agent_or_env_rate", "completed_tool_calls", "rate"),
    Metric("tool_latency_p50_ms", "tool_latency_samples"),
    Metric("tool_latency_p95_ms", "tool_latency_samples"),
    Metric("hook_latency_p50_ms", "hook_latency_samples"),
    Metric("hook_denial_rate", "hook_denial_observations", "rate"),
    Metric("strained_thread_rate", "context_threads", "rate"),
    Metric("transcript_total_mb", "sessions", "disk", duration_sensitive=True),
    Metric("transcript_max_session_mb", "sessions", "disk", duration_sensitive=True),
)
MIN_OBSERVATIONS = 20
MIN_BASELINE_DAYS = 5
MIN_AFTER_DAYS = 3
DEFINITION_SENSITIVE = frozenset({
    "friction_rate", "tool_error_rate", "agent_or_env_rate", "hook_denial_rate",
    "cold_start_avg_context_tokens", "cold_start_avg_cache_write_tokens",
    "main_cold_start_avg_context_tokens", "main_cold_start_p50_context_tokens",
    "main_cold_start_avg_cache_write_tokens",
})
V4_DEFINITION_CHANGES = {
    "codex": frozenset({
        "avg_context_tokens", "p95_context_tokens", "cold_start_avg_context_tokens",
        "cold_start_avg_cache_write_tokens", "main_cold_start_avg_context_tokens",
        "main_cold_start_p50_context_tokens", "main_cold_start_avg_cache_write_tokens",
        "cache_read_per_tool", "cache_write_per_tool", "cache_hit_ratio", "strained_thread_rate",
    }),
    "claude-code": frozenset({"hook_denial_rate", "hook_latency_p50_ms"}),
}
OPTIONAL_METRICS = frozenset({"strained_thread_rate", "main_cold_start_p50_context_tokens"})
ADDED_METRICS = frozenset({"main_cold_start_avg_context_tokens",
                          "main_cold_start_avg_cache_write_tokens", "agent_or_env_rate", *OPTIONAL_METRICS})
COVERAGE_ISSUES = ("unreadable_files", "parse_warnings", "invalid_timestamps")
COVERAGE_LEVEL = {"observed": 2, "partial_coverage": 1, "empty_window": 0, "no_sources": 0, "parse_failure": 0}


def _numeric(value: object) -> bool:
    return type(value) in (int, float) and 0 <= value <= 10**30 and math.isfinite(value)


def _validated_metrics(summary: object, *, daily: bool, legacy: bool) -> dict:
    if not isinstance(summary, dict):
        raise ValueError("Invalid snapshot metrics")
    if legacy:
        summary = dict(summary)
        summary["completed_tool_calls"] = summary.pop("completed_tools", None)
        summary["transcript_total_mb"] = summary.get("active_transcript_total_mb")
        if summary.get("hook_denial_basis") == "completed_tools":
            summary["hook_denial_basis"] = "completed_tool_calls"
    validated = {}
    basis = summary.get("hook_denial_basis")
    if basis in ("hook_runs", "completed_tool_calls"):
        validated["hook_denial_basis"] = basis
    elif not legacy:
        raise ValueError("Invalid hook denominator")
    for metric in METRICS:
        if daily and metric.kind == "disk":
            continue
        if legacy and metric.name in ADDED_METRICS:
            continue
        count = summary.get(metric.denominator)
        if (legacy or metric.name in OPTIONAL_METRICS) and (count is None or metric.name not in summary):
            continue
        if type(count) is not int or not _numeric(count) or metric.name not in summary:
            raise ValueError("Invalid snapshot observations")
        value = summary[metric.name]
        if value is not None and (not _numeric(value) or metric.kind == "rate" and value > 1):
            raise ValueError("Invalid snapshot metric")
        if value is None and count:
            continue
        if metric.name != "hook_denial_rate" or "hook_denial_basis" in validated:
            validated[metric.name] = value
            validated[metric.denominator] = count
    if not daily and type(summary.get("turns")) is int and _numeric(summary["turns"]):
        validated["turns"] = summary["turns"]
    return validated


def _validated_days(buckets: object, *, legacy: bool) -> dict:
    if not isinstance(buckets, dict):
        raise ValueError("Invalid daily buckets")
    result = {}
    for key, summary in buckets.items():
        if date.fromisoformat(key).isoformat() != key:
            raise ValueError("Invalid UTC bucket date")
        result[key] = _validated_metrics(summary, daily=True, legacy=legacy)
    return result


def _safe_window(window: object) -> dict:
    if not isinstance(window, dict):
        raise ValueError("Invalid snapshot window")
    bounds = []
    for key in ("since_utc", "until_utc"):
        value = window.get(key)
        if not isinstance(value, str):
            raise ValueError("Missing snapshot bound")
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            raise ValueError("Snapshot bound has no offset")
        bounds.append(parsed.timestamp())
    since, until = bounds
    if until < since:
        raise ValueError("Invalid snapshot duration")
    return {"since_utc": utc(since), "until_utc": utc(until), "duration_hours": (until - since) / 3600}


def load_snapshot(path: Path) -> dict:
    document = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(document, dict) or document.get("schema_version") not in ("0.2", SCHEMA_VERSION):
        raise ValueError("Unsupported snapshot schema")
    legacy = document["schema_version"] == "0.2"
    if legacy:
        document.setdefault("metric_definitions_version", "1")
    version = document.get("metric_definitions_version")
    if not isinstance(version, str) or not version.isascii() or not version.isdecimal():
        raise ValueError("Invalid metric definitions version")
    providers = document.get("providers")
    if (not isinstance(providers, list) or not providers or
            any(provider not in ALL_PROVIDER_NAMES for provider in providers) or len(set(providers)) != len(providers)):
        raise ValueError("Invalid snapshot providers")
    provider_stats = document.get("by_provider")
    daily = document.get("daily")
    if (not isinstance(provider_stats, dict) or not isinstance(daily, dict)
            or not isinstance(daily.get("by_provider"), dict)
            or set(provider_stats) != set(providers) or set(daily["by_provider"]) != set(providers)):
        raise ValueError("Missing snapshot providers")
    return {
        "schema_version": document["schema_version"], "metric_definitions_version": version,
        "window": _safe_window(document.get("window")), "providers": providers,
        "coverage_status": _coverage(document),
        "coverage": {provider: {"status": _provider_coverage(document, provider), **row}
                     for provider, row in _coverage_counts(document).items()},
        "overall": _validated_metrics(document.get("overall"), daily=False, legacy=legacy),
        "by_provider": {provider: _validated_metrics(provider_stats[provider], daily=False, legacy=legacy)
                        for provider in providers},
        "daily": {
            "overall": _validated_days(daily.get("overall"), legacy=legacy),
            "by_provider": {provider: _validated_days(daily["by_provider"][provider], legacy=legacy)
                            for provider in providers},
        },
    }


def _full_days(days: dict, window: dict) -> dict:
    since = datetime.fromisoformat(window["since_utc"]).timestamp()
    until = datetime.fromisoformat(window["until_utc"]).timestamp()
    result = {}
    for day, summary in days.items():
        start = datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp()
        if since <= start and start + 86400 <= until:
            result[day] = summary
    return result


def _row(metric: Metric, before: dict, after: dict, before_days: dict, after_days: dict,
         primary: str | None, reason: str | None) -> dict:
    key = metric.name
    previous, current = before.get(key), after.get(key)
    count_before, count_after = before.get(metric.denominator, 0), after.get(metric.denominator, 0)

    def qualifying(days: dict, summary: dict) -> list:
        return [
            day[key] for day in days.values()
            if day.get(metric.denominator, 0) >= MIN_OBSERVATIONS and day.get(key) is not None
            and (key != "hook_denial_rate" or day["hook_denial_basis"] == summary["hook_denial_basis"])
        ]

    band = qualifying(before_days, before)
    after_values = qualifying(after_days, after)
    if (key == "hook_denial_rate" and previous is not None and current is not None and
            before["hook_denial_basis"] != after["hook_denial_basis"]):
        reason = reason or "hook_denominator_changed"
    low, high = (min(band), max(band)) if len(band) >= MIN_BASELINE_DAYS else (None, None)
    diff = current - previous if previous is not None and current is not None else None
    same_edge_days = 0
    if reason:
        verdict = "not_comparable"
    elif (diff is None or min(count_before, count_after) < MIN_OBSERVATIONS or low is None
          or len(after_values) < MIN_AFTER_DAYS):
        verdict = "insufficient_data"
    else:
        floor = 0.02 if metric.kind == "rate" else abs(previous) * 0.10
        below_floor = abs(diff) < floor and not math.isclose(abs(diff), floor, rel_tol=1e-12)
        if current > high and diff > 0:
            same_edge_days = sum(value > high for value in after_values)
        elif current < low and diff < 0:
            same_edge_days = sum(value < low for value in after_values)
        if below_floor or same_edge_days * 2 <= len(after_values):
            verdict = "within_noise"
        elif key != primary:
            verdict = "moved"
        else:
            verdict = "improved" if (diff > 0) == metric.higher else "regressed"
    return {
        "metric": key,
        "role": "primary" if key == primary else "exploratory",
        "before": previous,
        "after": current,
        "diff": diff if not reason else None,
        "pct_change": 100 * diff / previous if not reason and diff is not None and previous else None,
        "observations_before": count_before,
        "observations_after": count_after,
        "qualifying_baseline_days": len(band),
        "qualifying_after_days": len(after_values),
        "after_days_crossing_same_edge": same_edge_days,
        "baseline_daily_min": low,
        "baseline_daily_max": high,
        "verdict": verdict,
        "reason": reason,
    }


def compute_delta(
    before: dict, after: dict, *, metric: str | None = None, providers: list[str] | None = None,
    at_mode: bool = False, partial_after: bool = False,
) -> dict:
    before_window, after_window = _safe_window(before["window"]), _safe_window(after["window"])
    b_hours, a_hours = before_window["duration_hours"], after_window["duration_hours"]
    before_set, after_set = set(before["providers"]), set(after["providers"])
    selected = providers if providers is not None else sorted(before_set | after_set)
    degraded = {
        provider for provider in before_set & after_set
        if _coverage_lost(_provider_coverage(before, provider), _provider_coverage(after, provider))
        or (at_mode and (_provider_coverage(before, provider) == "partial_coverage"
                         or _provider_coverage(after, provider) == "partial_coverage"))
    }
    aggregate_reason = None
    duration_reason = None
    if before_set != after_set or any(provider not in before_set for provider in selected):
        aggregate_reason = "provider_set_mismatch"
    elif _observed_providers(before) != _observed_providers(after):
        aggregate_reason = "observed_provider_set_changed"
    elif degraded or _coverage_lost(_coverage(before), _coverage(after)):
        aggregate_reason = "coverage_degraded"
    if not b_hours or (not partial_after and abs(a_hours - b_hours) > b_hours * 0.20):
        duration_reason = "window_duration_difference"

    before_version = before.get("metric_definitions_version", METRIC_DEFINITIONS_VERSION)
    after_version = after.get("metric_definitions_version", METRIC_DEFINITIONS_VERSION)
    versions = {before_version.lstrip("0"), after_version.lstrip("0")}
    legacy = any(snapshot.get("schema_version") == "0.2" for snapshot in (before, after))

    def compare(m: Metric, b: dict, a: dict, b_days: dict, a_days: dict,
                scoped_reason: str | None, changed: set[str]) -> dict:
        if legacy and m.name in ADDED_METRICS:
            return _row(m, {}, {}, {}, {}, metric, "schema_version_mismatch")
        if any(m.name not in row or m.denominator not in row for row in (b, a)):
            return _row(m, {}, {}, {}, {}, metric, scoped_reason or "metric_unavailable")
        reason = scoped_reason or duration_reason
        if m.kind == "disk":
            reason = "historical_disk_unavailable"
        elif not reason and m.name in changed:
            reason = "metric_definitions_changed"
        elif not reason and partial_after and m.duration_sensitive:
            reason = "partial_after"
        return _row(m, b, a, b_days, a_days, metric, reason)

    def rows(b: dict, a: dict, b_days: dict, a_days: dict, scope: list[str],
             scoped_reason: str | None = None) -> list[dict]:
        b_days, a_days = _full_days(b_days, before_window), _full_days(a_days, after_window)
        changed = set()
        if len(versions) > 1:
            if versions != {"3", "4"}:
                changed.update(DEFINITION_SENSITIVE)
            if versions - {"", "1", "2", "3"}:
                for provider in scope:
                    changed.update(V4_DEFINITION_CHANGES.get(provider, ()))
        return [compare(m, b, a, b_days, a_days, scoped_reason, changed) for m in METRICS]

    def provider_reason(provider: str) -> str | None:
        if provider not in before_set & after_set:
            return "provider_set_mismatch"
        return "coverage_degraded" if provider in degraded else None

    # A subset of providers has no saved overall percentiles. Keep those
    # overall values scoped to the saved provider set and withhold a verdict.
    restriction = "overall_provider_subset" if set(selected) != before_set else None
    if restriction and len(selected) == 1 and set(selected) <= before_set & after_set:
        provider = selected[0]
        overall = rows(before["by_provider"][provider], after["by_provider"][provider],
                       before["daily"]["by_provider"][provider], after["daily"]["by_provider"][provider],
                       [provider], provider_reason(provider))
    else:
        overall = rows(before["overall"], after["overall"], before["daily"]["overall"], after["daily"]["overall"],
                       selected, aggregate_reason or restriction)
    by_provider = {
        provider: rows(before["by_provider"].get(provider, {}), after["by_provider"].get(provider, {}),
                       before["daily"]["by_provider"].get(provider, {}), after["daily"]["by_provider"].get(provider, {}),
                       [provider], provider_reason(provider))
        for provider in selected
    }
    return {
        "schema_version": SCHEMA_VERSION,
        "at_mode": at_mode,
        "before_window": before_window,
        "after_window": after_window,
        "partial_after": partial_after,
        "primary_metric": metric,
        "before_coverage_status": _coverage(before),
        "after_coverage_status": _coverage(after),
        "before_coverage": _coverage_counts(before),
        "after_coverage": _coverage_counts(after),
        "overall": overall,
        "by_provider": by_provider,
        "summary": {
            f"{verdict}_count": sum(row["verdict"] == verdict for row in overall)
            for verdict in ("improved", "regressed", "moved", "within_noise", "insufficient_data", "not_comparable")
        },
    }


def _coverage_status(value: object) -> str | None:
    return value if isinstance(value, str) and value in COVERAGE_LEVEL else None


def _coverage(snapshot: dict) -> str | None:
    return _coverage_status(snapshot.get("coverage_status"))


def _provider_coverage(snapshot: dict, provider: str) -> str | None:
    coverage = snapshot.get("coverage")
    row = coverage.get(provider) if isinstance(coverage, dict) else None
    if not isinstance(row, dict):
        return None
    status = _coverage_status(row.get("status"))
    if status == "observed" and any(_numeric(row.get(key)) and row[key] for key in COVERAGE_ISSUES):
        return "partial_coverage"
    return status


def _coverage_lost(before: str | None, after: str | None) -> bool:
    return before is not None and after is not None and COVERAGE_LEVEL[after] < COVERAGE_LEVEL[before]


def _observed_providers(snapshot: dict) -> set[str]:
    # Derive observed coverage from validated summary counts for saved snapshots.
    return {provider for provider, summary in snapshot["by_provider"].items()
            if summary.get("turns", 0) or summary.get("completed_tool_calls", 0)}


def _coverage_counts(snapshot: dict) -> dict:
    counts = snapshot.get("coverage")
    if not isinstance(counts, dict):
        return {}
    fields = ("files_matched", "files_scanned", "files_skipped_stale",
              "unreadable_files", "parse_warnings", "invalid_timestamps")
    return {
        name: {key: row[key] for key in fields if type(row.get(key)) is int and _numeric(row[key])}
        for name in snapshot["providers"] if isinstance(row := counts.get(name), dict)
    }
