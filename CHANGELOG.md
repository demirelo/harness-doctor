# Changelog

## Unreleased

## 0.3.0 · 2026-12-27

- Indexed pending Codex usage records so long tool loops can reconcile delayed usage without scanning the entire turn for each response.
- Ranked sessions before building detailed rows and streamed new private snapshots to lower peak memory. The output formats and metric definitions stay the same.
- Kept Codex quota samples inside their own comparison windows. Withheld quiet Stop-hook advice when Claude Code coverage has gaps.
- Added `repeats` for Claude Code and Codex. It ranks repeated commands and scripts within each project and can show local references to paired calls and results. It uses existing logs and writes no state.
- Used a 1M context window for Claude Fable, Claude Mythos, and every Claude Opus from 4.6. Only Opus 5.5 had it, so threads on the other models could show as strained at a fifth of the real limit.

## 0.2.2 · 2026-12-07

- Added `stop_hook_denials` and `stop_hook_duration_ms_sum` to provider summaries. Stop blocks are counted apart from PreToolUse denials. Metric definitions stay at version `4`.
- Suggested `quiet-stop-hook` when a seven-day window shows 100 or more Stop/SubagentStop hook runs with zero blocks. Older snapshots without `stop_hook_denials` never trigger it. Terminal, HTML, and `--errors --json` output show Stop blocks next to Stop hook runs.

## 0.2.1 · 2026-12-07

- Prevented `scripts/install-skill.sh` (even with `--force`) from replacing any target overlapping the repository checkout.
- Rejected Windows UNC and device paths before reading project `.mcp.json` or plugin install directories.
- Scoped Claude-specific `autoCompactWindow` and CLI helper isolation levers strictly to `claude-code` (with `codex exec --ephemeral` guidance for `codex`).
- Gradually trimmed compact JSON `suggestions` (dropping repeated `safety` text first, then trimming one suggestion at a time) and reserved Windows CRLF bytes under the 8,000-byte budget.
- Matched Claude skill frontmatter `name:` alongside directory names, counted command-type hooks only toward `hook-dispatcher`, and fixed HTML findings pills to show `NO_DATA` or `PARTIAL COVERAGE` instead of `HEALTHY` when coverage has gaps.
- Allow-listed saved baseline and calibrated-window keys in `thresholds.py` under `mode: strict`.
- Trimmed `README.md` with technical details in `docs/reference.md`, fixed `sessions --sort` keys (`max_context`, `cache`), hardened the one-prompt setup audit, and updated `assets/banner-doctor.svg` and `scripts/release.sh`.

## 0.2.0 · 2026-12-07

- Reconciled delayed Codex usage records with cumulative checkpoints and turn order. Preserved the primary timestamp for paired records.
- Counted Claude Code Stop hook executions, durations, and denials from summaries and matching attachments once per execution.
- Reported inner Codex `exec` and `wait` nonzero process exits separately from tool failures and friction.
- Weighted partial UTC dates in calibration and current consumption rates. Described token, quota, and activity signals as observations.
- Reported numeric Claude Code initial skill listing and prompt snapshot metadata alongside the static inventory.
- Marked budget trims in compact JSON with `omitted` and gave expanded error breakdowns and provider consumption priority.
- Simplified the offline HTML UI by collapsing detailed finding metrics, cold-start breakdowns, top threads, inventory, error attribution, and per-provider delta tables by default using pure HTML `<details>` drawers.
- Updated the README report preview (`assets/banner-doctor.svg`) with collapsed detail drawers and the `Suggested cuts` preview.
- Suggested reversible cuts (`suggestions[]`) when a scan shows an unused MCP server over seven days (`unused-mcp`), 10+ uncalled skills over seven days or 50+ observed turn-1 skills across skills, legacy `~/.claude/commands/`, `~/.agents/skills/`, and `enabledPlugins` (`unused-skills`), four or more hook commands (`hook-dispatcher`), a rules file over its line budget (`rules-index`), or an active transcript at or above 200 MB (`long-thread`, noting `modelSettings.<model>.autoCompactWindow` on Claude Code). `doctor --json --full` includes the cuts; saved snapshots do not.
- Expanded shell-block and `avg-context` finding levers, `SKILL.md`, `primitives/README.md`, and `README.md` with CLI helper isolation flags (`--no-session-persistence`, explicit read-only `--tools`, `--strict-mcp-config`, `--setting-sources ""`), `autoCompactWindow`, reversible skill archival, and a single copy-pasteable setup audit prompt.
- Ignored stale calibrated thresholds from older metric definitions with an explicit recalibration warning, filtered Claude plugins by `enabledPlugins`, excluded `leadingTools`/missing fallback from prompt tool-definition medians, recovered truncated/multi-value Codex inner exit receipts, matched Claude Stop `blockingError.command` receipts cleanly, and expanded Claude Bash/approval block detection while excluding non-error oversized result notices.
- Bumped metric definitions to version 4. Delta withholds affected Codex context and cache metrics and Claude Code hook metrics across versions 3 and 4.

## 0.1.0 · 2026-12-03

- Added an offline triage report for Claude Code, Codex, and Antigravity with a provider table, ranked findings, anonymous thread summaries, and reversible changes to test.
- Added compact agent JSON below 8,000 UTF-8 bytes. Added schema 0.3 snapshots with metric definitions version 3, full UTC day buckets, and legacy snapshot comparisons where compatible.
- Added a one-hour modification-time margin to skip stale files and a single-pass scan for `delta --at`. The default comparison uses seven days per side, requires a strict majority of qualifying after-days to cross the same baseline edge, and withholds verdicts in `--at` mode whenever single-pass coverage is partial.
- Split harness friction, agent or environment errors, and work or external errors. Added explicit failure checks, per-session kind, separate main-thread and subagent cold starts, and scan-wide model capacity inference across undeclared threads.
- Reconciled Codex response usage across tool events. Deduplicated Claude messages across files. Kept Antigravity tool calls pending across progress records.
- Tightened public model matching. Grouped MCP tools by salted server label and published saved salts atomically. Kept state creation behind `doctor --save`.
- Counted shared skills once, estimated descriptions from frontmatter, and reported unknown configuration or usage counts. The installer uses the shared skill directory for Codex.
- Added the MIT license, 24-hour local baseline, and seven-day A/A results.
- Kept three CLI commands. Use `doctor --save` for snapshots, `doctor --errors` for error attribution, and leading flags as shorthand for `doctor`.
- Added TTY-only ANSI terminal styling (`NO_COLOR` and pipe safe) and optional zero-script offline `--html PATH` visual reports for `doctor` and `delta` without creating persistent state.
- Added user-calibrated thresholds (`--calibrate`, `--set`, `--thresholds`) with `target`/`guardrail` intent, plus offline subscription quota and daily consumption pace tracking with `harness_related`, `mixed`, and `workload_driven` labels.
- Added normalized block reasons from bounded diagnostics. Counted hook denials reported in tool results and excluded normal `wait` and `wait_agent` polling timeouts from tool errors.
- Added local labels for interactive text and explicit `--reveal` on `doctor` and `sessions`. Added `--redact` to force strict output. Saved snapshots, HTML, and thresholds always use strict redaction.
- Added median and p90 cold-start context, model and project breakdowns, and direct one-turn verification. Excluded carried-over Claude Code starts. Counted plugin skills and configured versus observed MCP servers.
- Capped automatic calibration guardrails at built-in defaults. Compared burn against active-day means and maxima, gated quota pace on meaningful use, and compared token volume with turn and call volume.
- Labeled the primary delta metric and clarified that normal workload changes can move exploratory metrics across seven-day windows.
