# Changelog

## Unreleased

- Added `unused-skills` (10+ uncalled skills over a seven-day window, or 50+ observed skills on turn 1 across skills, legacy `~/.claude/commands/`, `~/.agents/skills/`, and `enabledPlugins`) and `long-thread` (active transcripts at or above 200 MB, noting `modelSettings.<model>.autoCompactWindow` on Claude Code) to `suggestions[]`.
- Expanded shell-block and `avg-context` finding levers, `SKILL.md`, `primitives/README.md`, and `README.md` with CLI helper isolation flags (`--no-session-persistence`, explicit read-only `--tools`, `--strict-mcp-config`, `--setting-sources ""`), `autoCompactWindow`, reversible skill archival, and a single copy-pasteable setup audit prompt.

## 0.2.0 · 2026-12-04

- Reconciled delayed Codex usage records with cumulative checkpoints and turn order. Preserved the primary timestamp for paired records.
- Counted Claude Code Stop hook executions, durations, and denials from summaries and matching attachments once per execution.
- Reported inner Codex `exec` and `wait` nonzero process exits separately from tool failures and friction.
- Weighted partial UTC dates in calibration and current consumption rates. Described token, quota, and activity signals as observations.
- Reported numeric Claude Code initial skill listing and prompt snapshot metadata alongside the static inventory.
- Marked budget trims in compact JSON with `omitted` and gave expanded error breakdowns and provider consumption priority.
- Simplified the offline HTML UI by collapsing detailed finding metrics, cold-start breakdowns, top threads, inventory, error attribution, and per-provider delta tables by default using pure HTML `<details>` drawers.
- Updated the README report preview so finding verification and secondary sections start collapsed.
- Suggested a reversible cut when a seven-day scan shows an MCP server with no attributed calls, four or more hook commands, or a rules file over its line budget. The hook action applies only when commands share one event and one matcher. Shorter windows do not treat missing MCP calls as non-use. `doctor --json --full` includes the cuts. A saved snapshot does not.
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
