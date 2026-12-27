"""Window summaries, UTC day buckets, and coverage-based diagnostics."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone

from . import METRIC_DEFINITIONS_VERSION, SCHEMA_VERSION
from .errors import AGENT_OR_ENV, ERROR_BUCKETS, FRICTION
from .models import CollectedData, HookMetric, QuotaSample, Session, ToolMetric, TurnMetric
from .privacy import SNAPSHOT_PRIVACY


STRAIN_AVERAGE = 0.65
STRAIN_PEAK = 0.85


def utc(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat()


def percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    rank = pct / 100 * (len(ordered) - 1)
    lower = int(rank)
    upper = min(lower + 1, len(ordered) - 1)
    return ordered[lower] + (rank - lower) * (ordered[upper] - ordered[lower])


def ratio(numerator: float, denominator: int) -> float | None:
    return numerator / denominator if denominator else None


def _cold_summary(turns: list[TurnMetric], prefix: str) -> dict:
    contexts = [turn.context_tokens for turn in turns if turn.context_tokens]
    context_sum = sum(contexts)
    cache_write = sum(turn.cache_write_tokens for turn in turns)
    return {
        f"{prefix}cold_start_count": len(turns),
        f"{prefix}cold_start_context_count": len(contexts),
        f"{prefix}cold_start_context_sum": context_sum,
        f"{prefix}cold_start_cache_write_sum": cache_write,
        f"{prefix}cold_start_avg_context_tokens": ratio(context_sum, len(contexts)),
        f"{prefix}cold_start_p50_context_tokens": percentile(contexts, 50),
        f"{prefix}cold_start_p90_context_tokens": percentile(contexts, 90),
        f"{prefix}cold_start_avg_cache_write_tokens": ratio(cache_write, len(turns)),
    }


def _cold_breakdown(sessions: dict[tuple[str, str], Session]) -> dict:
    models, projects = defaultdict(list), defaultdict(list)
    startup = []
    for session in sessions.values():
        if session.kind != "main":
            continue
        startup.extend(session.startup_attachments.values())
        for turn in session.turns:
            if turn.is_cold_start and turn.context_tokens:
                models[turn.model].append(turn.context_tokens)
                projects[session.project_hash].append(turn.context_tokens)

    def rank(groups: dict, label: str) -> list[dict]:
        ordered = sorted(groups.items(), key=lambda item: (-len(item[1]), item[0]))
        return [{label: name, "count": len(values), "p50_context_tokens": percentile(values, 50),
                 "avg_context_tokens": sum(values) / len(values)} for name, values in ordered[:3]]

    result = {"by_model": rank(models, "model"), "by_project": rank(projects, "project")}
    skill_counts = [item.initial_skills for item in startup if item.initial_skills is not None]
    skill_tokens = [item.skill_tokens_estimate for item in startup if item.skill_tokens_estimate is not None]
    prompts = [item for item in startup if item.prompt_parts is not None]
    if skill_counts or skill_tokens or prompts:
        result["observed_startup"] = {
            "initial_skill_samples": sum(item.initial_skills is not None or item.skill_tokens_estimate is not None
                                         for item in startup),
            "p50_initial_skill_count": percentile(skill_counts, 50),
            "p50_initial_skill_tokens_estimate": percentile(skill_tokens, 50),
            "prompt_snapshots": len(prompts),
            "p50_system_prompt_parts": percentile([item.prompt_parts for item in prompts], 50),
            "p50_system_prompt_chars": percentile([item.prompt_chars for item in prompts], 50),
            "p50_prompt_tool_definitions": percentile(
                [item.tool_definitions for item in prompts if item.tool_definitions is not None], 50,
            ),
        }
    return result


def _block_reasons(tools: list[ToolMetric]) -> dict[str, int]:
    reasons = Counter(tool.block_reason for tool in tools if tool.block_reason)
    return dict(sorted(reasons.items(), key=lambda item: (-item[1], item[0])))


def _inferred_hook_denials(tools: list[ToolMetric], hooks: list[HookMetric]) -> int:
    tool_hooks = [hook for hook in hooks if hook.denied and
                  hook.hook_event in ("PreToolUse", "PostToolUse", "PostToolUseFailure", "unknown")]
    matched = {hook.tool_use_id for hook in tool_hooks if hook.tool_use_id}
    unmatched = sum(tool.error_category == "hook_denial" and tool.hook_call_id not in matched for tool in tools)
    return max(0, unmatched - sum(not hook.tool_use_id for hook in tool_hooks))


@dataclass(slots=True)
class Sample:
    turns: list[TurnMetric] = field(default_factory=list)
    tools: list[ToolMetric] = field(default_factory=list)
    hooks: list[HookMetric] = field(default_factory=list)
    inferred_hook_denials: int = 0
    pending: int = 0
    compactions: int = 0
    api_errors: int = 0
    main_cold: list[TurnMetric] = field(default_factory=list)
    subagent_cold: list[TurnMetric] = field(default_factory=list)
    context_threads: int = 0
    strained_threads: int = 0
    subagent_turns: int = 0
    quota_samples: list[QuotaSample] = field(default_factory=list)

    def add_thread_shares(self, average: float | None, peak: float | None) -> None:
        if average is not None and peak is not None:
            self.context_threads += 1
            self.strained_threads += average >= STRAIN_AVERAGE or peak >= STRAIN_PEAK

    def add_turn(self, turn: TurnMetric, kind: str) -> None:
        self.turns.append(turn)
        if kind == "subagent":
            self.subagent_turns += 1
        if turn.is_cold_start:
            (self.subagent_cold if kind == "subagent" else self.main_cold).append(turn)

    def add(self, session: Session) -> None:
        for turn in session.turns:
            self.add_turn(turn, session.kind)
        self.tools.extend(session.tools)
        self.hooks.extend(session.hooks)
        self.inferred_hook_denials += _inferred_hook_denials(session.tools, session.hooks)
        self.pending += len(session.pending)
        self.compactions += len(session.compactions)
        self.api_errors += len(session.api_errors)
        self.quota_samples.extend(session.quota_samples)

    def summarize(self) -> dict:
        contexts = [turn.context_tokens for turn in self.turns if turn.context_tokens]
        completed = len(self.tools)
        errors = Counter(tool.error_category for tool in self.tools if tool.is_error)
        friction = sum(errors[key] for key in FRICTION)
        agent_or_env = sum(errors[key] for key in AGENT_OR_ENV)
        tool_latencies = [tool.duration_ms for tool in self.tools if tool.duration_ms is not None]
        hook_latencies = [hook.duration_ms for hook in self.hooks if hook.duration_ms is not None]
        hook_runs = len(self.hooks) + self.inferred_hook_denials
        hook_denials = sum(hook.denied for hook in self.hooks) + self.inferred_hook_denials
        hook_observations = hook_runs if self.hooks else completed
        stop_hooks = [hook for hook in self.hooks if hook.hook_event in ("Stop", "SubagentStop")]
        stop_durations = [hook.duration_ms for hook in stop_hooks if hook.duration_ms is not None]
        read = sum(turn.cache_read_tokens for turn in self.turns)
        write = sum(turn.cache_write_tokens for turn in self.turns)
        incoming = sum(turn.input_tokens for turn in self.turns)
        non_cache = sum(turn.non_cache_tokens for turn in self.turns)
        total = sum(turn.total_tokens for turn in self.turns)
        prompt = sum(contexts)
        tool_errors = sum(errors.values())
        return {
            "turns": len(self.turns),
            "subagent_turns": self.subagent_turns,
            "completed_tool_calls": completed,
            "pending_tool_calls": self.pending,
            "tool_errors": tool_errors,
            "friction_errors": friction,
            "agent_or_env_errors": agent_or_env,
            "work_external_errors": tool_errors - friction - agent_or_env,
            "api_errors": self.api_errors,
            "inner_nonzero_process_exits": sum(tool.inner_nonzero_exits for tool in self.tools),
            "stop_hook_runs": len(stop_hooks),
            "stop_hook_denials": sum(hook.denied for hook in stop_hooks),
            "stop_hook_duration_ms_sum": round(float(sum(stop_durations)), 1),
            "tool_error_rate": ratio(tool_errors, completed),
            "friction_rate": ratio(friction, completed),
            "agent_or_env_rate": ratio(agent_or_env, completed),
            "context_sum": prompt,
            "context_count": len(contexts),
            "avg_context_tokens": ratio(prompt, len(contexts)),
            "p95_context_tokens": percentile(contexts, 95),
            "max_context_tokens": max(contexts, default=0),
            "context_threads": self.context_threads,
            "strained_threads": self.strained_threads,
            "strained_thread_rate": ratio(self.strained_threads, self.context_threads),
            **_cold_summary(self.main_cold + self.subagent_cold, ""),
            **_cold_summary(self.main_cold, "main_"),
            **_cold_summary(self.subagent_cold, "subagent_"),
            "input_tokens_sum": incoming,
            "cache_read_sum": read,
            "cache_write_sum": write,
            "non_cache_tokens_sum": non_cache,
            "total_tokens_sum": total,
            "prompt_tokens_sum": prompt,
            "output_tokens_sum": sum(turn.output_tokens for turn in self.turns),
            "cache_hit_ratio": ratio(read, prompt),
            "cache_read_per_tool": ratio(read, completed),
            "cache_write_per_tool": ratio(write, completed),
            "tool_latency_samples": len(tool_latencies),
            "tool_latency_p50_ms": percentile(tool_latencies, 50),
            "tool_latency_p95_ms": percentile(tool_latencies, 95),
            "hook_latency_samples": len(hook_latencies),
            "hook_latency_p50_ms": percentile(hook_latencies, 50),
            "hook_runs": hook_runs,
            "hook_denials": hook_denials,
            "hook_denial_observations": hook_observations,
            "tool_hook_denials": errors["hook_denial"],
            "hook_denial_rate": ratio(hook_denials, hook_observations),
            "hook_denial_basis": "hook_runs" if self.hooks else "completed_tool_calls",
            "compactions": self.compactions,
        }


def _context_default(model: str) -> int:
    family = model.lower().replace(".", "-").split("-")
    if family[0] == "gemini" or family[:2] in (["claude", "fable"], ["claude", "mythos"]):
        return 1_000_000
    if family[:2] == ["claude", "opus"]:
        # Opus has a 1M window from version 4.6. A part with more than two digits is a release date.
        version = [int(part) for part in family[2:4] if part.isdigit() and len(part) <= 2]
        return 1_000_000 if version >= [4, 6] else 200_000
    if family[0] in ("claude", "gpt", "o1", "o2", "o3", "o4", "codex"):
        return 200_000
    return 0


def _model_maxima(data: CollectedData) -> dict[str, int]:
    maxima = defaultdict(int)
    for session in data.sessions.values():
        for turn in session.turns:
            if not turn.declared_window:
                maxima[turn.model] = max(maxima[turn.model], turn.context_tokens)
    return maxima


def _context_share(
    turns: list[TurnMetric],
    model_max: dict[str, int],
    daily: dict[str, list[float]] | None = None,
) -> dict:
    shares = []
    sources = set()
    capacities = set()
    for turn in turns:
        if not turn.context_tokens:
            continue
        if turn.declared_window:
            capacity, source = turn.declared_window, "declared"
        else:
            capacity = _context_default(turn.model)
            source = "default" if capacity else "unknown"
            peak = model_max.get(turn.model, 0)
            if capacity and peak > capacity:
                source = "inferred"
                capacity = max(capacity, 1_000_000)
                while peak > capacity:
                    capacity *= 2
        sources.add(source)
        if capacity:
            capacities.add(capacity)
            share = turn.context_tokens / capacity
            shares.append(share)
            if daily is not None:
                day = datetime.fromtimestamp(turn.timestamp, timezone.utc).date().isoformat()
                daily[day].append(share)
    return {
        "avg_context_share": ratio(sum(shares), len(shares)),
        "max_context_share": max(shares, default=None),
        "context_window_tokens": next(iter(capacities)) if len(capacities) == 1 else None,
        "window_source": next((source for source in ("inferred", "declared", "default") if source in sources), "unknown"),
        "window_sources": sorted(sources) or ["unknown"],
    }


def _session_summary(provider: str, session: Session, until_ts: float, context: dict) -> dict:
    errors = Counter(tool.error_category for tool in session.tools if tool.is_error)
    sample = Sample()
    sample.add(session)
    sample.add_thread_shares(context["avg_context_share"], context["max_context_share"])
    return {
        "provider": provider,
        "session_hash": session.session_hash,
        "kind": session.kind,
        "project_hash": session.project_hash,
        "models": sorted({turn.model for turn in session.turns}),
        "first_seen_ts": session.first_seen_ts,
        "age_hours_at_window_end": (
            (until_ts - session.first_seen_ts) / 3600 if session.first_seen_ts is not None else None
        ),
        "transcript_bytes": session.transcript_bytes,
        "error_categories": dict(errors.most_common()),
        "top_block_reasons": _block_reasons(session.tools),
        **context,
        **sample.summarize(),
    }


def _summaries(sessions: dict[tuple[str, str], Session], thread_context: dict) -> tuple[dict, dict]:
    sample, days = Sample(), defaultdict(Sample)
    sizes = []

    def day_key(timestamp: float) -> str:
        return datetime.fromtimestamp(timestamp, timezone.utc).date().isoformat()

    def bucket(timestamp: float) -> Sample:
        return days[day_key(timestamp)]

    for key, session in sessions.items():
        context, daily = thread_context[key]
        sample.add(session)
        sample.add_thread_shares(context["avg_context_share"], context["max_context_share"])
        for day, shares in daily.items():
            days[day].add_thread_shares(sum(shares) / len(shares), max(shares))
        sizes.append(session.transcript_bytes)
        for turn in session.turns:
            bucket(turn.timestamp).add_turn(turn, session.kind)
        tool_days, hook_days = defaultdict(list), defaultdict(list)
        for tool in session.tools:
            day = bucket(tool.timestamp)
            day.tools.append(tool)
            if tool.error_category == "hook_denial":
                tool_days[day_key(tool.timestamp)].append(tool)
        for hook in session.hooks:
            bucket(hook.timestamp).hooks.append(hook)
            if hook.denied:
                hook_days[day_key(hook.timestamp)].append(hook)
        for day, tools in tool_days.items():
            days[day].inferred_hook_denials += _inferred_hook_denials(tools, hook_days.get(day, []))
        for timestamp in session.pending:
            bucket(timestamp).pending += 1
        for timestamp in session.compactions:
            bucket(timestamp).compactions += 1
        for timestamp in session.api_errors:
            bucket(timestamp).api_errors += 1
    summary = sample.summarize()
    summary.update({
        "sessions": len(sessions),
        "transcript_total_mb": sum(sizes) / 1_000_000,
        "transcript_max_session_mb": max(sizes, default=0) / 1_000_000,
    })
    return summary, {key: days[key].summarize() for key in sorted(days)}


def _summarize_quota(samples: list[QuotaSample]) -> dict | None:
    if not samples:
        return None
    seen = set()
    latest: dict[str, QuotaSample] = {}
    hits: dict[str, int] = defaultdict(int)
    for sample in samples:
        key = (sample.timestamp, sample.slot, sample.window_minutes, round(sample.used_percent, 4), sample.limit_reached)
        if key in seen:
            continue
        seen.add(key)
        if sample.limit_reached:
            hits[sample.slot] += 1
        current = latest.get(sample.slot)
        if current is None or (sample.timestamp, sample.used_percent) >= (current.timestamp, current.used_percent):
            latest[sample.slot] = sample
    slots = {}
    for slot, sample in sorted(latest.items()):
        pace_ratio = projected_used = projected_hours = None
        if sample.resets_at and sample.resets_at > sample.timestamp:
            window_sec = sample.window_minutes * 60
            elapsed_sec = window_sec - (sample.resets_at - sample.timestamp)
            if elapsed_sec > 0:
                elapsed_pct = max(0.0, min(100.0, 100.0 * elapsed_sec / window_sec))
                if (elapsed_pct >= 5.0 and sample.used_percent > 0) or sample.used_percent >= 50.0:
                    pace_ratio = round(sample.used_percent / max(elapsed_pct, 1.0), 2)
                    projected_used = round(min(999.0, pace_ratio * 100.0), 1)
                    if pace_ratio > 1.0 and sample.used_percent < 100.0:
                        rate_per_hour = sample.used_percent / (elapsed_sec / 3600.0)
                        projected_hours = round((100.0 - sample.used_percent) / rate_per_hour, 1)
        slots[slot] = {
            "window_hours": round(sample.window_minutes / 60, 2),
            "used_percent": sample.used_percent,
            "resets_at_utc": utc(sample.resets_at) if sample.resets_at else None,
            "observed_at_utc": utc(sample.timestamp),
            "plan_type": sample.plan_type,
            "limit_hits": hits[slot],
            "pace_ratio": pace_ratio,
            "projected_used_percent": projected_used,
            "projected_exhaustion_hours": projected_hours,
        }
    return {
        "slots": slots,
        "max_pace_ratio": max((row["pace_ratio"] for row in slots.values() if row["pace_ratio"] is not None), default=None),
        "max_used_percent": max((row["used_percent"] for row in slots.values()), default=None),
        "limit_hits": sum(hits.values()),
        "plan_type": next((row["plan_type"] for row in slots.values() if row["plan_type"]), None),
    }


SECONDS_PER_DAY = 86_400
DAILY_RATES = {
    "tokens_per_day": ("total_tokens_sum", 1),
    "non_cache_tokens_per_day": ("non_cache_tokens_sum", 1),
    "cache_read_tokens_per_day": ("cache_read_sum", 1),
    "output_tokens_per_day": ("output_tokens_sum", 1),
    "turns_per_day": ("turns", 2),
    "calls_per_day": ("completed_tool_calls", 2),
}


def active_utc_days(daily: dict, since: float, until: float) -> list[tuple[dict, float]]:
    active = []
    for date, row in daily.items():
        if row.get("turns", 0) <= 0:
            continue
        midnight = datetime.fromisoformat(date).replace(tzinfo=timezone.utc).timestamp()
        fraction = (min(until, midnight + SECONDS_PER_DAY) - max(since, midnight)) / SECONDS_PER_DAY
        if fraction > 0:
            active.append((row, fraction))
    return active


def consumption_rates(rows: list[dict], days: float) -> dict:
    return {rate: round(sum(row.get(count, 0) for row in rows) / days, precision)
            for rate, (count, precision) in DAILY_RATES.items()}


def _consumption_summary(summary: dict, quota: dict | None, active: list[tuple[dict, float]],
                         elapsed_days: float, sessions_rows: list[dict]) -> dict:
    active_days = sum(fraction for _, fraction in active)
    days = active_days or elapsed_days or 1.0
    rate_rows = [row for row, _ in active] or [summary]
    total = summary["total_tokens_sum"]
    turns = summary["turns"]
    ranked = sorted(
        (row for row in sessions_rows if row.get("total_tokens_sum")),
        key=lambda row: (row["total_tokens_sum"], row["non_cache_tokens_sum"], row["turns"]),
        reverse=True,
    )[:2]
    top_burn = [
        {
            "session_hash": row["session_hash"],
            "kind": row["kind"],
            "model": row["models"][0] if len(row["models"]) == 1 else "multiple" if row["models"] else "unknown",
            "turns": row["turns"],
            "total_tokens": row["total_tokens_sum"],
            "non_cache_tokens": row["non_cache_tokens_sum"],
            "share_of_tokens": round(100.0 * row["total_tokens_sum"] / total, 1) if total else None,
        }
        for row in ranked
    ]
    return {
        "active_day_equivalents": round(active_days, 6),
        **consumption_rates(rate_rows, days),
        "threads_per_day": round(summary["sessions"] / (elapsed_days or 1.0), 2),
        "subagent_turn_share": ratio(summary["subagent_turns"], turns),
        "quota": quota,
        "top_burn_threads": top_burn,
    }


def scan_coverage(data: CollectedData, providers: list[str]) -> tuple[dict, str]:
    coverage = {provider: asdict(data.coverage[provider]) for provider in providers}
    statuses = {value["status"] for value in coverage.values()}
    if statuses & {"observed", "partial_coverage"}:
        status = "observed" if statuses == {"observed"} else "partial_coverage"
    else:
        status = next(value for value in ("parse_failure", "empty_window", "no_sources") if value in statuses)
    return coverage, status


def window_info(label: str, since: float, until: float) -> dict:
    return {"label": label, "since_utc": utc(since), "until_utc": utc(until),
            "duration_hours": (until - since) / 3600}


def rank_sessions(data: CollectedData, until_ts: float, metric: str, limit: int) -> list[dict]:
    """Rank on the requested metric, then compute the full rows only for winners."""
    if not limit:
        return []
    maxima = _model_maxima(data)

    def value(session: Session):
        if metric == "turns":
            return len(session.turns)
        if metric == "transcript_bytes":
            return session.transcript_bytes
        if metric == "tool_errors":
            return sum(tool.is_error for tool in session.tools)
        if metric == "friction_rate":
            friction = sum(tool.error_category in FRICTION for tool in session.tools if tool.is_error)
            return ratio(friction, len(session.tools))
        if metric == "cache_read_per_tool":
            return ratio(sum(turn.cache_read_tokens for turn in session.turns), len(session.tools))
        if metric == "max_context_share":
            return _context_share(session.turns, maxima)[metric]
        contexts = [turn.context_tokens for turn in session.turns if turn.context_tokens]
        if metric == "max_context_tokens":
            return max(contexts, default=0)
        if metric == "avg_context_tokens":
            return ratio(sum(contexts), len(contexts))
        raise ValueError("Unknown session metric")

    def rank(key):
        session = data.sessions[key]
        score = value(session)
        return score is not None, score or 0, len(session.turns)

    # Snapshot rows start in provider/hash order. Stable sorting preserves that tie-break.
    keys = sorted(data.sessions)
    keys.sort(key=rank, reverse=True)
    rows = []
    for key in keys[:limit]:
        session = data.sessions[key]
        rows.append(_session_summary(key[0], session, until_ts, _context_share(session.turns, maxima)))
    return rows


def build_snapshot(data: CollectedData, window_label: str, since_ts: float, until_ts: float, providers: list[str]) -> dict:
    model_max = _model_maxima(data)
    thread_context = {}
    for key, session in data.sessions.items():
        daily_shares = defaultdict(list)
        thread_context[key] = _context_share(session.turns, model_max, daily_shares), daily_shares
    overall, daily = _summaries(data.sessions, thread_context)
    by_provider, daily_by_provider, breakdown = {}, {}, {}
    for provider in providers:
        sessions = {key: session for key, session in data.sessions.items() if key[0] == provider}
        by_provider[provider], daily_by_provider[provider] = _summaries(sessions, thread_context)
        breakdown[provider] = _cold_breakdown(sessions)
    rows = []
    by_category, by_tool, inner_by_wrapper = Counter(), Counter(), Counter()
    for key, session in sorted(data.sessions.items()):
        rows.append(_session_summary(key[0], session, until_ts, thread_context[key][0]))
        by_category.update(tool.error_category for tool in session.tools if tool.is_error)
        by_tool.update(tool.tool_name for tool in session.tools if tool.is_error)
        for tool in session.tools:
            if tool.inner_nonzero_exits and tool.process_wrapper:
                inner_by_wrapper[tool.process_wrapper] += tool.inner_nonzero_exits
    top = sorted(rows, key=lambda row: row["tool_errors"] + row["hook_denials"] + row["api_errors"], reverse=True)
    top = [
        {key: row[key] for key in ("provider", "session_hash", "project_hash", "completed_tool_calls",
                                  "tool_errors", "friction_errors", "hook_denials", "api_errors", "error_categories")}
        for row in top if row["tool_errors"] or row["hook_denials"] or row["api_errors"]
    ][:20]
    coverage, status = scan_coverage(data, providers)
    rows_by_provider = {provider: [] for provider in providers}
    for row in rows:
        rows_by_provider[row["provider"]].append(row)
    quota_samples = {provider: [] for provider in providers}
    for (provider, _), session in data.sessions.items():
        if provider in quota_samples and session.quota_samples:
            quota_samples[provider].extend(session.quota_samples)
    elapsed_days = (until_ts - since_ts) / SECONDS_PER_DAY
    consumption = {
        "overall": _consumption_summary(overall, None, active_utc_days(daily, since_ts, until_ts), elapsed_days, rows),
        "by_provider": {
            provider: _consumption_summary(
                by_provider[provider],
                _summarize_quota(quota_samples[provider]),
                active_utc_days(daily_by_provider[provider], since_ts, until_ts),
                elapsed_days, rows_by_provider[provider],
            )
            for provider in providers
        },
    }
    return {
        "schema_version": SCHEMA_VERSION,
        "privacy": SNAPSHOT_PRIVACY.copy(),
        "metric_definitions_version": METRIC_DEFINITIONS_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "window": window_info(window_label, since_ts, until_ts),
        "providers": providers,
        "coverage_status": status,
        "coverage": coverage,
        "overall": overall,
        "by_provider": by_provider,
        "consumption": consumption,
        "cold_start_breakdown": breakdown,
        "daily": {"overall": daily, "by_provider": daily_by_provider},
        "error_attribution": {
            "by_category": dict(by_category.most_common()),
            "by_tool": dict(by_tool.most_common()),
            "inner_nonzero_process_exits": overall["inner_nonzero_process_exits"],
            "inner_nonzero_by_wrapper": dict(inner_by_wrapper.most_common()),
            "wrappers_with_nonzero_process_exits": sum(tool.inner_nonzero_exits > 0 for tool in data.tools),
            "by_bucket": {name: sum(by_category[category] for category in categories)
                          for name, categories in ERROR_BUCKETS.items()},
            "friction_by_category": {key: count for key, count in by_category.most_common() if key in FRICTION},
            "top_error_sessions": top,
            "top_block_reasons": _block_reasons(data.tools),
        },
        "sessions": rows,
    }
