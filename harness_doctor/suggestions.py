"""Reversible cuts suggested from a local scan.

The cues come from a measured guardrail audit: unused MCP servers, many hook
commands, and rules files over a line budget. A suggestion names a candidate
for this window. It does not change configuration. Measure latency, context
size, or token use after a change.
"""

from __future__ import annotations

MIN_MCP_WINDOW_HOURS = 168
HOOK_DISPATCH_AT = 4
SAFETY = "Check ownership, references, and rollback before disabling anything. Change one setting and keep a backup."
PATHS = {
    "claude-code": {
        "rules": "$CLAUDE_CONFIG_DIR/CLAUDE.md or ~/.claude/CLAUDE.md",
        "hooks": "$CLAUDE_CONFIG_DIR/settings.json or ~/.claude/settings.json",
        "mcp": "$CLAUDE_CONFIG_DIR/settings.json or ~/.claude/settings.json, ~/.claude.json, project .mcp.json, or enabled plugins",
    },
    "codex": {
        "rules": "$CODEX_HOME/AGENTS.md or ~/.codex/AGENTS.md",
        "hooks": "$CODEX_HOME/hooks.json or ~/.codex/hooks.json, and [[hooks]] in $CODEX_HOME/config.toml or ~/.codex/config.toml",
        "mcp": "$CODEX_HOME/config.toml or ~/.codex/config.toml",
    },
    "antigravity": {
        "rules": "~/.gemini/GEMINI.md",
        "hooks": "~/.gemini/config/hooks.json or ~/.gemini/settings.json",
        "mcp": "~/.gemini/antigravity/mcp_config.json or ~/.gemini/settings.json",
    },
}


def suggest_cuts(snapshot: dict) -> list[dict]:
    """Return evidence-backed cuts. Unused MCP requires a seven-day window."""
    if snapshot.get("coverage_status") not in ("observed", "partial_coverage"):
        return []
    hours = snapshot.get("window", {}).get("duration_hours") or 0
    inventory = snapshot.get("cold_start_inventory") or {}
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
