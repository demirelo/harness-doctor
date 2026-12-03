---
name: harness-doctor
description: Diagnose local coding-agent context use, tool friction, and cold starts. Use one offline report to propose one reversible change and a seven-day check.
---

Run one command.

```sh
harness-doctor doctor --json
```

If the command is unavailable on PATH, run the bundled `scripts/harness-doctor`
with the same arguments.

- Check `health`, `coverage`, and `consumption`. Report gaps before interpreting counts.
  When `health` is `no_data`, explain the recovery step.
- Help the user calibrate personal thresholds if uncalibrated (`harness-doctor doctor --window 7d --calibrate`) and set explicit `target` or `guardrail` budgets with `--set [provider.]metric=value[:target|guardrail]|off` instead of relying only on global defaults.
- When `usage-pace` fires, inspect `root_cause`: propose harness optimizations for `harness_related` (`cold_start_bloat`, `context_cache_thrash`, `retry_churn`, `subagent_fanout`), but report `workload_driven` spikes accurately without unnecessary config changes.
- Read `findings[]`. Explain the first finding using its observed value,
  threshold, denominator, and evidence note.
- If `findings: []`, report a quiet or incomplete scan and propose no unsupported changes.
- Propose one lever with `reversible: true`. Use its logical config path.
  Check ownership, references, and rollback before suggesting any deletion.
- Ask before editing any file or setting.
- Give the user `verify.command` and `verify.earliest_date`. Explain that a
  delta measures a change across windows and can reflect workload differences.
  If the change is made later, set `--at` to the next UTC date after the change.
  Set the earliest verification date seven days after that split.
- When the user asks for a visual report, pass `--html PATH` to `doctor` or
  `delta` to write a private `0600` offline HTML file without creating state.
- Ephemeral session aliases rotate across unsaved runs unless a saved or supplied salt keeps them stable.
