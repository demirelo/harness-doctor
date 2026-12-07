# Harness Doctor Reference

Detailed contract for terminal/JSON/HTML output, calibration thresholds, transcript accounting, and seven-day delta verdicts.

## Terminal, JSON, and HTML reports

`doctor --json` prints a `harness-doctor.diagnosis/1` object with health, coverage, window bounds, provider summaries, inventory, and up to three findings and threads. Output stays below 8,000 UTF-8 bytes including the newline and uses ASCII escapes for Windows terminals. When the budget trims evidence, `omitted` lists the affected sections or fields. A listed field can still have partial data. Use `--full` for complete detail.

Claude Code provider rows count `stop_hook_runs`, `stop_hook_denials` (Stop/SubagentStop blocks only, never PreToolUse denials), and `stop_hook_duration_ms_sum`. These additive fields keep metric definitions version `4`; snapshots without `stop_hook_denials` never trigger `quiet-stop-hook`.

Use `--errors --json` to include tool failure categories, normalized block reasons, top tools, top error threads, and inner Codex exits. Expanded output gives these breakdowns and provider consumption summaries priority over calibration notes, coverage detail, and top threads. Findings give an observed value, threshold, denominator, reversible lever, and verification command. Levers that disable configuration include a safety check.

`doctor` and `sessions` show local project names and transcript paths in interactive text mode when available. The doctor inventory also shows local MCP server and skill names. Piped text and JSON default to strict redaction. Use `--reveal` to show these labels explicitly or `--redact` to hide them in a terminal. `--save`, `--html`, and thresholds files always use strict redaction.

`doctor --html PATH` and `delta --html PATH` render a self-contained light/dark HTML report with inline SVG provider charts, consumption pace cards, findings cards, suggested cuts, and collapsed drill-down drawers (`<details>`). HTML files contain zero `<script>` tags and zero network URLs, write with owner-only permissions (`chmod 0600` on POSIX systems such as Linux and macOS; Windows uses the default ACL of the folder) without creating persistent salt/state files, apply strict redaction, and refuse to overwrite unrelated files or directories. The writer refuses a symlink as the final path entry; it does not check symlinks in parent folders.

`doctor --json --full` prints the schema 0.3 snapshot (including `suggestions` when present). `doctor --json --save [PATH]` keeps the compact diagnosis on stdout and writes the full snapshot to disk for `delta` without generated suggestions. A bare `--save` writes under `~/.local/state/harness-doctor/snapshots/` (overridable via `HARNESS_DOCTOR_HOME` or `XDG_STATE_HOME`). A saved salt keeps aliases stable; `HARNESS_DOCTOR_SALT` (or `HARNESS_TELEMETRY_SALT`, `>= 16` chars after trimming) overrides it without creating a salt file.

## Thresholds, calibration, and consumption pace

Built-in reference heuristics:

| Metric | Default threshold |
| --- | --- |
| `cold_start` (median main-thread) | `45,000` tokens |
| `cache_per_tool` | `100,000` tokens/tool |
| `avg_context` | `250,000` tokens |
| `friction` | `8%` |
| `agent_env` | `5%` |
| `strained` | `20%` of threads |
| `quota_pace` / `burn_ratio` | `1.5x` |

Run `doctor --window 7d --calibrate` to save personal active-day baselines and guardrails into a private `thresholds.json` file (`chmod 0600` on POSIX) without creating a salt file. Automatic guardrails stay at or below built-in defaults. Adjust any threshold explicitly with `--set [provider.]metric=value[:target|guardrail]|off` (`cold_start`, `cache_per_tool`, `avg_context`, `friction`, `agent_env`, `strained`, `hook_latency`, `hook_denials`, `quota_pace`, `burn_ratio`, `daily_non_cache`, `daily_tokens`).

Active UTC dates count turns; partial start/end dates are weighted by elapsed fraction. Profiles from older metric definitions emit `stale_profile: true` and ignore old calibrated baselines/guardrails (preserving explicit `:target` / `:guardrail` rules) until recalibrated. Relative token alerts must exceed both the baseline rate times the threshold and the peak daily rate. Quota pace requires at least 15% use in the quota window; use `>= 80%` or a reported limit hit triggers on its own.

## Coverage and accounting

| Provider | Transcript source | Prompt context accounting |
| --- | --- | --- |
| Claude Code | `~/.claude/projects` or `$CLAUDE_CONFIG_DIR/projects` | Uncached input + cache reads + cache writes. Streamed chunks for the same message count as one turn per session. |
| Codex | `~/.codex/sessions` or `$CODEX_HOME/sessions` | Input includes cached input; cache writes count when reported. Reconciles delayed primary and fallback usage with response/turn IDs, usage signatures, and cumulative checkpoints. |
| Antigravity | `transcript.jsonl` under `~/.t3/userdata/providers/antigravity` or `~/.gemini` | Uncached input + cache reads + cache writes. |

- **Stale skipping & exit codes:** Files whose mtime is >1h older than the window start are skipped; selected files are read from line 1 to preserve cold starts and pending calls. Exit `0` = observed activity (including partial coverage), `3` = no observed turns/calls, `2` = usage/comparison/file error.
- **Errors & hooks:** Error buckets separate `harness_friction`, `agent_or_env`, and `work_or_external` using completed calls as denominator. Normal `wait`/`wait_agent` polling timeouts count as completed calls. Codex code-mode `exec`/`wait` inner nonzero exits are counted separately from wrapper failures. Claude Code Stop summaries and matching attachment receipts are deduplicated; because successful PreToolUse checks leave no receipt, inspect raw `hook_denials` directly as the PreToolUse block signal.
- **Cold starts & context share:** Main-thread and subagent cold starts are tracked separately (excluding carried-over/compacted Claude Code starts). Strained threads qualify at 65% average or 85% peak context share. Built-in defaults: `1M` for Gemini and Claude Opus 5.5; `200k` for Claude Sonnet/Haiku, GPT, o-series, and Codex families, with scan-wide tier inference when any turn exceeds the default.
- **Inventory:** Covers user rules, hooks, skills (`~/.claude/skills`, `~/.codex/skills`, `~/.gemini/skills`, `~/.agents/skills`), enabled Claude plugins (`enabledPlugins`), and configured vs observed MCP servers. Claude Code also reports observed turn-1 skill counts/tokens and prompt snapshot sizes alongside static inventory. Antigravity reads `~/.gemini/config/hooks.json` and `~/.gemini/antigravity/mcp_config.json`, falling back to `~/.gemini/settings.json`.
- **Installer paths:** `./scripts/install-skill.sh` links runtime files into `~/.agents/skills`, `~/.claude/skills` (or `$CLAUDE_CONFIG_DIR`), `$CODEX_HOME/skills` when set, `~/.gemini/config/skills` when present, and the CLI into `~/.local/bin` (protecting unmanaged targets unless `--force` is passed).

## Compare windows (`delta`)

`delta --at YYYY-MM-DD --days N` scans eligible files once with before window `[at − N days, at)` and after window `[at, min(now, at + N days))` (default `N=7`). While the after window is open, `partial_after: true` withholds cache-per-tool comparisons.

- **Insufficient data:** `< 20` pooled observations on either side, `< 5` qualifying baseline days, or `< 3` qualifying after days (a qualifying day is a full UTC day with `>= 20` observations).
- **Within noise:** Movement must be `>= 10%` for tokens/latency or `>= 2` percentage points for rates, cross the baseline daily band, and have a strict majority of qualifying after days cross the same edge.
- **Improved / regressed / moved:** Primary metric (`--metric NAME`) reports `improved` or `regressed`; exploratory rows report `moved`.
- **Not comparable:** Mismatched providers, degraded coverage, saved window duration mismatch `> 20%`, differing hook denominators, missing metrics, or disk rows. Metric definitions version 4 withholds changed Codex context/cache metrics and Claude Code hook metrics against version 3.
