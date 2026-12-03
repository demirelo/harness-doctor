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
- Use `--errors` for normalized block reasons and hook denials. A normal `wait` or `wait_agent` polling timeout is a completed call.
- Read configured and observed MCP counts separately. Check user and plugin skill description costs before recommending changes.
- Use `harness-doctor doctor --window 7d --calibrate` to measure an active-day baseline. Automatic guardrails stay at or below built-in defaults. Use `--set [provider.]metric=value:guardrail` to accept a higher value explicitly.
- When `usage-pace` fires, inspect `root_cause`: propose harness optimizations for `harness_related` (`cold_start_bloat`, `context_cache_thrash`, `retry_churn`, `subagent_fanout`), but report `workload_driven` spikes accurately without unnecessary config changes.
- Read `findings[]`. Explain the first finding using its observed value,
  threshold, denominator, and evidence note.
- If `findings: []`, report a quiet or incomplete scan and propose no unsupported changes.
- Propose one lever with `reversible: true`. Use its logical config path.
  Check ownership, references, and rollback before suggesting any deletion.
- Ask before editing any file or setting.
- Give the user `verify.command` and its earliest UTC date when present. For a cold-start finding, compare the first turn of one fresh main thread before and after the change. The finding uses the provider's median clean start.
- For `delta --at`, set the split to the next UTC date after the change and allow seven days after it. The primary metric tests the chosen change. Normal workload shifts can move exploratory metrics with identical configuration.
- Use `--reveal` for local project, transcript, MCP, and skill labels when requested. Use `--redact` to hide labels in a terminal. Saved snapshots, HTML, and thresholds always use strict redaction.
- When the user asks for a visual report, pass `--html PATH` to `doctor` or
  `delta` to write a private `0600` offline HTML file without creating state.
- Ephemeral session aliases rotate across unsaved runs unless a saved or supplied salt keeps them stable.
