"""Reversible cuts suggested from a local scan.

The cues come from a measured guardrail audit: unused MCP servers, large unused
skill or command sets, many hook commands, rules files over a line budget, and
oversized long-lived threads, and Stop hooks that never blocked over a week. A suggestion names a candidate for this window.
It does not change configuration. Measure latency, context size, or token use
after a change.
"""

from __future__ import annotations

MIN_MCP_WINDOW_HOURS = 168
MIN_SKILL_WINDOW_HOURS = 168
UNUSED_SKILL_CUT_AT = 10
OBSERVED_SKILL_CUT_AT = 50
HOOK_DISPATCH_AT = 4
LONG_THREAD_MB_AT = 200.0
MIN_STOP_HOOK_WINDOW_HOURS = 168
QUIET_STOP_HOOK_RUNS_AT = 100
SAFETY = "Check ownership, references, and rollback before disabling anything. Change one setting and keep a backup."
PATHS = {
    "claude-code": {
        "rules": "$CLAUDE_CONFIG_DIR/CLAUDE.md or ~/.claude/CLAUDE.md",
        "hooks": "$CLAUDE_CONFIG_DIR/settings.json or ~/.claude/settings.json",
        "mcp": "$CLAUDE_CONFIG_DIR/settings.json or ~/.claude/settings.json, ~/.claude.json, project .mcp.json, or enabled plugins",
        "skills": "$CLAUDE_CONFIG_DIR/skills, ~/.claude/skills, ~/.claude/commands, ~/.agents/skills, or enabledPlugins in settings.json",
        "threads": "$CLAUDE_CONFIG_DIR/settings.json (modelSettings.<model>.autoCompactWindow) or start a fresh thread",
    },
    "codex": {
        "rules": "$CODEX_HOME/AGENTS.md or ~/.codex/AGENTS.md",
        "hooks": "$CODEX_HOME/hooks.json or ~/.codex/hooks.json, and [[hooks]] in $CODEX_HOME/config.toml or ~/.codex/config.toml",
        "mcp": "$CODEX_HOME/config.toml or ~/.codex/config.toml",
        "skills": "$CODEX_HOME/skills, ~/.codex/skills, or ~/.agents/skills",
        "threads": "$CODEX_HOME/AGENTS.md or start a fresh thread",
    },
    "antigravity": {
        "rules": "~/.gemini/GEMINI.md",
        "hooks": "~/.gemini/config/hooks.json or ~/.gemini/settings.json",
        "mcp": "~/.gemini/antigravity/mcp_config.json or ~/.gemini/settings.json",
        "skills": "~/.gemini/config/skills, ~/.gemini/skills, or ~/.agents/skills",
        "threads": "~/.gemini/GEMINI.md or start a fresh thread",
    },
}


def suggest_cuts(snapshot: dict) -> list[dict]:
    """Return evidence-backed cuts. Unused MCP and unused skills require a seven-day window."""
    if snapshot.get("coverage_status") not in ("observed", "partial_coverage"):
        return []
    hours = snapshot.get("window", {}).get("duration_hours") or 0
    inventory = snapshot.get("cold_start_inventory") or {}
    by_provider = snapshot.get("by_provider") or {}
    suggestions = []
    for provider, inv in inventory.get("by_provider", {}).items():
        paths = PATHS.get(provider)
        if paths is None or not isinstance(inv, dict):
            continue
        mcp = inv.get("mcp") or {}
        usage = mcp.get("usage") or {}
        unused = usage.get("count")
        if (hours >= MIN_MCP_WINDOW_HOURS and usage.get("status") == "no_calls_observed"
                and isinstance(unused, int) and unused >= 1):
            noun = "server has" if unused == 1 else "servers have"
            suggestions.append(_item(
                "unused-mcp", provider,
                f"{unused} configured MCP {noun} no attributed calls in this window.",
                "Review one unused server. Back up the MCP config and disable that one server.",
                paths["mcp"], "main_cold_start_avg_context_tokens",
            ))
        unused_skills = 0
        for key in ("skills", "plugin_skills"):
            sk_usage = (inv.get(key) or {}).get("usage") or {}
            count = sk_usage.get("count")
            if sk_usage.get("status") == "no_calls_observed" and isinstance(count, int):
                unused_skills += count
        startup = inv.get("observed_startup") or {}
        observed_skills = startup.get("p50_initial_skill_count")
        observed_tokens = startup.get("p50_initial_skill_tokens_estimate")
        has_observed_bloat = isinstance(observed_skills, (int, float)) and observed_skills >= OBSERVED_SKILL_CUT_AT
        if (hours >= MIN_SKILL_WINDOW_HOURS and unused_skills >= UNUSED_SKILL_CUT_AT) or has_observed_bloat:
            parts = []
            if hours >= MIN_SKILL_WINDOW_HOURS and unused_skills >= UNUSED_SKILL_CUT_AT:
                parts.append(f"{unused_skills} configured skills have no attributed calls in this window.")
            if has_observed_bloat:
                tok_note = f" (~{int(observed_tokens)} tokens)" if isinstance(observed_tokens, (int, float)) else ""
                parts.append(f"Observed startup loads {int(observed_skills)} skills{tok_note} on turn 1.")
            suggestions.append(_item(
                "unused-skills", provider,
                " ".join(parts),
                "Archive unused skill or slash-command directories in a private folder outside every discovery path, "
                "with a restore MANIFEST.json (never hard-delete), "
                "or disable an unused plugin, then compare one fresh main thread.",
                paths["skills"], "main_cold_start_avg_context_tokens",
            ))
        hooks = (inv.get("hooks") or {}).get("count")
        if isinstance(hooks, int) and hooks >= HOOK_DISPATCH_AT:
            suggestions.append(_item(
                "hook-dispatcher", provider,
                f"{hooks} hook commands are configured.",
                "If commands share one event and one matcher, combine those commands into one dispatcher. "
                "Verify that Read is unhooked before a p50 comparison. "
                "Measure the same hooked tool before and after. "
                "The aggregate hook p50 describes all hook commands together.",
                paths["hooks"], "hook_latency_p50_ms",
            ))
        stop_row = by_provider.get(provider) or {}
        stop_runs = stop_row.get("stop_hook_runs")
        stop_denials = stop_row.get("stop_hook_denials")
        # Missing Claude records could hide a block. Gaps in other providers are irrelevant.
        coverage = snapshot.get("coverage", {}).get(provider, {})
        if (provider == "claude-code" and coverage.get("status") == "observed"
                and hours >= MIN_STOP_HOOK_WINDOW_HOURS and isinstance(stop_runs, int)
                and stop_runs >= QUIET_STOP_HOOK_RUNS_AT and isinstance(stop_denials, int) and stop_denials == 0):
            dur_ms = stop_row.get("stop_hook_duration_ms_sum")
            duration = (f" ({dur_ms / 1000:.1f}s total recorded duration)."
                        if isinstance(dur_ms, (int, float)) and dur_ms > 0 else ".")
            suggestions.append(_item(
                "quiet-stop-hook", provider,
                f"{stop_runs:,} Stop hook runs had 0 blocking decisions in this window" + duration,
                "Review Stop and SubagentStop hooks in settings.json and project .claude/settings.local.json. "
                "Keep safety and approval controls in place. Check whether each hook injects context or logs output. "
                "With approval, back up settings and test one optional change. Compare latency and verify behavior.",
                paths["hooks"], "hook_latency_p50_ms",
            ))
        over = (inv.get("rules") or {}).get("lines_over_budget")
        if isinstance(over, int) and over > 0:
            suggestions.append(_item(
                "rules-index", provider,
                f"The rules file is {over} lines over its budget.",
                "Keep the active rules file inside the budget. "
                "Move rarely needed notes out of that file. "
                "A later lookup uses tokens on the turns that need those notes.",
                paths["rules"], "main_cold_start_avg_context_tokens",
            ))
        max_mb = (by_provider.get(provider) or {}).get("transcript_max_session_mb")
        if isinstance(max_mb, (int, float)) and max_mb >= LONG_THREAD_MB_AT:
            cap_hint = (
                " Set modelSettings.<model>.autoCompactWindow (for example 300000) to bound active context."
                if provider == "claude-code" else ""
            )
            suggestions.append(_item(
                "long-thread", provider,
                f"Largest active session transcripts total {max_mb:.1f} MB (threshold {LONG_THREAD_MB_AT:.0f} MB).",
                "Rotate long-lived coordinator threads onto a fresh handoff and archive completed transcripts."
                + cap_hint,
                paths["threads"], "cache_read_per_tool",
            ))
    return suggestions


def _item(identifier: str, provider: str, evidence: str, action: str, path: str, metric: str) -> dict:
    return {
        "id": identifier,
        "provider": provider,
        "evidence": evidence,
        "action": action,
        "path": path,
        "metric": metric,
        "safety": SAFETY,
    }
