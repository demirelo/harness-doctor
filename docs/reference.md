# Harness Doctor Reference

Detailed contract for terminal/JSON/HTML output, calibration thresholds, transcript accounting, and seven-day delta verdicts.

## Terminal, JSON, and HTML reports

`doctor --json` prints a `harness-doctor.diagnosis/1` object with health, coverage, window bounds, provider summaries, inventory, and up to three findings and threads. Output stays below 8,000 UTF-8 bytes including the newline and uses ASCII escapes for Windows terminals. When the budget trims evidence, `omitted` lists the affected sections or fields. A listed field can still have partial data. Use `--full` for complete detail.

Claude Code provider rows count `stop_hook_runs`, `stop_hook_denials` (Stop/SubagentStop blocks only, never PreToolUse denials), and `stop_hook_duration_ms_sum`. These additive fields keep metric definitions version `4`; snapshots without `stop_hook_denials` never trigger `quiet-stop-hook`. The suggestion requires `coverage.claude-code.status` to be `observed` because missing records could hide a block. Gaps in other providers do not suppress this check.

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
- **Cold starts & context share:** Main-thread and subagent cold starts are tracked separately (excluding carried-over/compacted Claude Code starts). Strained threads qualify at 65% average or 85% peak context share. Built-in defaults: `1M` for Gemini, Claude Fable, Claude Mythos, and Claude Opus 4.6 or later; `200k` for earlier Claude Opus, Claude Sonnet/Haiku, GPT, o-series, and Codex families, with scan-wide tier inference when any turn exceeds the default.
- **Inventory:** Covers user rules, hooks, skills (`~/.claude/skills`, `~/.codex/skills`, `~/.gemini/skills`, `~/.agents/skills`), enabled Claude plugins (`enabledPlugins`), and configured vs observed MCP servers. Claude Code also reports observed turn-1 skill counts/tokens and prompt snapshot sizes alongside static inventory. Antigravity reads `~/.gemini/config/hooks.json` and `~/.gemini/antigravity/mcp_config.json`, falling back to `~/.gemini/settings.json`.
- **Installer paths:** `./scripts/install-skill.sh` links runtime files into `~/.agents/skills`, `~/.claude/skills` (or `$CLAUDE_CONFIG_DIR`), `$CODEX_HOME/skills` when set, `~/.gemini/config/skills` when present, and the CLI into `~/.local/bin` (protecting unmanaged targets unless `--force` is passed).

## Scan cost

The scanner still reads each selected file from the start. For explicit Codex turn IDs, it keeps unpaired usage records by stream. When multiple records accumulate for a turn, the first search from the opposite stream builds a signature index. An exact response ID takes precedence. Otherwise, it prefers the newest compatible matching signature and uses a differing signature only when one candidate remains. A large backlog of delayed usage can require extra memory.

`sessions --limit N` computes model capacity across the entire window, ranks every session, and builds detailed rows for the requested results. It keeps normalized events and session keys in memory. `doctor --save` streams the full snapshot into a private temporary file before publication. Replacing an existing snapshot still requires reading and validating the old file. See the [reproducible scan measurements](../experiments/001-offline-scans.md).

## Compare windows (`delta`)

`delta --at YYYY-MM-DD --days N` scans eligible files once with before window `[at − N days, at)` and after window `[at, min(now, at + N days))` (default `N=7`). Each window includes only its own Codex quota samples. While the after window is open, `partial_after: true` withholds cache-per-tool comparisons.

- **Insufficient data:** `< 20` pooled observations on either side, `< 5` qualifying baseline days, or `< 3` qualifying after days (a qualifying day is a full UTC day with `>= 20` observations).
- **Within noise:** Movement must be `>= 10%` for tokens/latency or `>= 2` percentage points for rates, cross the baseline daily band, and have a strict majority of qualifying after days cross the same edge.
- **Improved / regressed / moved:** Primary metric (`--metric NAME`) reports `improved` or `regressed`; exploratory rows report `moved`.
- **Not comparable:** Mismatched providers, degraded coverage, saved window duration mismatch `> 20%`, differing hook denominators, missing metrics, or disk rows. Metric definitions version 4 withholds changed Codex context/cache metrics and Claude Code hook metrics against version 3.

## Find repeated work (`repeats`)

`harness-doctor repeats --window 7d --json` returns `harness-doctor.repeats/1`. It scans Claude Code and Codex by default. Use `--providers` to select either. Antigravity lacks the project and call identity needed for this report.

- **Scope.** Each group belongs to one recorded working directory. `--project .` selects the current directory after lexical path normalization. Relative paths start at the physical working directory. Windows groups paths without regard to case. Subdirectories and separate worktrees stay separate. The scan uses the Claude session or Codex turn directory at call time. It does not interpret shell directory changes, tool-specific working directory overrides, or symlinks. Calls without an absolute local project count under `skipped_unknown_project`.
- **Time.** Both call and result must fall in the window. Reuse `window.until_utc` with `--until` and the same `--window` to keep later activity out of the review. The cutoff cannot restore deleted or edited logs.
- **Inputs.** The default groups identical command strings, argument lists, or code bodies within each family. It ignores wrapper options such as timeout. `--by family` combines variants using fixed labels based on command prefixes or wrapper type. A Codex `exec` body counts once even if it mentions several processes. A shell reference in code does not establish that a process ran. `--search TEXT` checks for a case-sensitive literal substring in the input before grouping. For argument lists it checks each argument separately. Avoid sensitive search terms in shell history.
- **Counts.** The adapters pair calls and results by ID. The scan drops copied calls with the same provider, project, ID, start time, and input. When copies share a history, the scan assigns a shared call to the session with the earliest observed start, then prefers a main session, then the earliest last tool result. Sorted file order breaks remaining ties. This is a heuristic because the logs can omit fork ancestry. `matched_calls` counts eligible pairs before group thresholds. Coverage describes the source scan, so a healthy scan can still have zero matches. Exit codes follow the coverage rules above.
- **Ranking.** A group needs two calls and at least `--min-sessions` distinct sessions (default 2). Use 1 to include repeats inside one session. The report orders groups by session count, call count, then latest result. It shows ten groups by default. Compare `total_groups` with the length of `groups` before increasing `--limit`.
- **Interpretation.** Check `subagent_sessions`, `top_session_share_pct`, and `distinct_inputs` before treating a pattern as common work. Check `tool_errors` separately from `inner_nonzero_exits`. One wrapper can contain multiple process exits. Repeated inputs alone cannot establish wasted effort or successful execution.
- **Evidence.** Text and JSON hide paths by default, including in a terminal. `--reveal` adds the project path and up to two recent call/result line pairs from different sessions. The report never prints command or result bodies. Keep paths private. Input and project aliases follow the same salt rules as `doctor`. No report data enters snapshots, thresholds, or HTML.
