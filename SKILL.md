---
name: harness-doctor
description: Diagnose local coding-agent context use, tool friction, and cold starts. Use one offline report to propose one reversible change and select a verification method.
---

Run one command.

```sh
harness-doctor doctor --json
```

If the command is unavailable on PATH, run the bundled `scripts/harness-doctor`
with the same arguments.

- Check `health`, `coverage`, and `consumption`. Report gaps before interpreting counts.
  When `health` is `no_data`, explain the recovery step.
- Check `omitted` before interpreting missing evidence. Read `--full` when a trimmed section matters.
- Use `--errors` for normalized block reasons and hook denials. Review Codex inner process exits separately from wrapper failures and friction. A normal `wait` or `wait_agent` polling timeout is a completed call. Claude Code hook counts include deduplicated Stop executions (PreToolUse successes are unlogged, so read raw `hook_denials` directly as the PreToolUse block signal).
- Read configured and observed MCP counts separately. Plugin inventory reflects enabled Claude plugins (`enabledPlugins`). For Claude Code cold starts, compare observed initial skill counts and estimated tokens with the static inventory. Prompt snapshots provide sizes and explicit `tools` definition counts.
- Use `harness-doctor doctor --window 7d --calibrate` to measure an active-day baseline. Partial UTC dates count by elapsed fraction. Profiles from older metric definitions trigger `stale_profile: true` and ignore old calibrated baselines/guardrails until recalibrated. Automatic guardrails stay at or below built-in defaults. Use `--set [provider.]metric=value:guardrail` to accept a higher value explicitly.
- When `usage-pace` fires, compare token volume, quota use, and activity. Interpret `root_cause` and `drivers` as observational signals. Use a controlled comparison to test one suspected cause.
- Read `findings[]`. Explain the first finding using its observed value,
  threshold, denominator, and evidence note.
- Read `suggestions[]` when it is present. Each item is one reversible cut
  from this scan: an MCP server with no attributed calls, four or more hook
  commands, or a rules file over its line budget. A window shorter than seven
  days does not show the unused-MCP cut. Apply none of them until the user
  agrees. Plain `doctor` prints every suggestion. `doctor --json --full` includes
  them on that print. If `suggestions` is listed in `omitted`, use one of those
  two. Compact `--json` can drop the key to stay within the size budget.
- If `findings` is empty, check `suggestions`, `omitted`, and coverage before reporting a quiet scan.
- Propose one lever with `reversible: true`. Use its logical config path.
  Check ownership, references, and rollback before suggesting any deletion.
- Ask before editing any file or setting.
- Give the user `verify.command` and its earliest UTC date when present. For a cold-start finding, compare the first turn of one fresh main thread before and after the change. The finding uses the provider's median clean start.
- For `delta --at`, set the split to the next UTC date after the change and allow seven days after it. The primary metric tests the chosen change. Normal workload shifts can move exploratory metrics with identical configuration. Version 4 changes Codex context and cache metrics and Claude Code hook metrics. Delta withholds those comparisons against version 3.
- Use `--reveal` for local project, transcript, MCP, and skill labels when requested. Use `--redact` to hide labels in a terminal. Saved snapshots, HTML, and thresholds always use strict redaction.
- When the user asks for a visual report, pass `--html PATH` to `doctor` or
  `delta` to write a private `0600` offline HTML file without creating state.
- Ephemeral session aliases rotate across unsaved runs unless a saved or supplied salt keeps them stable.
