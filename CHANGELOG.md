# Changelog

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
- Added user-calibrated thresholds (`--calibrate`, `--set`, `--thresholds`) with `target`/`guardrail` intent, plus offline subscription quota and daily consumption pace tracking that attributes spikes to `harness_related`, `mixed`, or `workload_driven` causes.

- Added normalized block reasons from bounded diagnostics. Counted hook denials reported in tool results and excluded normal `wait` and `wait_agent` polling timeouts from tool errors.
- Added local labels for interactive text and explicit `--reveal` on `doctor` and `sessions`. Added `--redact` to force strict output. Saved snapshots, HTML, and thresholds always use strict redaction.
- Added median and p90 cold-start context, model and project breakdowns, and direct one-turn verification. Excluded carried-over Claude Code starts. Counted plugin skills and configured versus observed MCP servers.
- Capped automatic calibration guardrails at built-in defaults. Compared burn against active-day means and maxima, gated quota pace on meaningful use, and used burn per turn or call to distinguish workload growth from harness overhead.
- Labeled the primary delta metric and clarified that normal workload changes can move exploratory metrics across seven-day windows.
