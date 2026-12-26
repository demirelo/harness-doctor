# Candidate methods

Test one reversible change at a time. Choose a primary metric and compare seven-day windows. Check coverage and workload in both windows.

## Isolate an ephemeral Claude helper

For a trusted, self-contained prompt that needs no project configuration, try this invocation.

```sh
claude -p --no-session-persistence --tools "Read,Grep,Glob" --allowedTools "Read,Grep,Glob" --disallowedTools "Bash,Write,Edit" --strict-mcp-config --setting-sources "" 'Summarize the supplied text in five lines.' < input.txt
```

Or use `--bare -p --no-session-persistence` for minimal trusted prompts. Check that the helper has the instructions and tools it needs. A helper that skips session persistence leaves no transcript for Harness Doctor; evaluate its impact using per-turn/per-tool ratios (and friction rate) rather than raw session/token totals, and measure output quality and turnaround separately. [Claude Code CLI flags](https://code.claude.com/docs/en/cli-reference)

## Test a shorter handoff

Rank sessions with `harness-doctor sessions --sort context_share`. Check the model context capacity and whether completed work fills the current thread. Run a bounded task in a fresh thread with a short handoff. Keep the old thread available. Track `p95_context_tokens` and review task quality.

## Test one user-level configuration change

Run `harness-doctor doctor --json`. Use the cold-start finding and inventory to choose one rule, optional hook, MCP server, or skill to review. A zero-use observation only describes the scan window. Check ownership, references, and rollback before removing an item. Work from a backup and change one setting.

Track `main_cold_start_avg_context_tokens` or `main_cold_start_avg_cache_write_tokens` if the change targets starting context. Record when you made the change and follow the report's verification command after the full after window.

## Cuts a seven-day scan can suggest

`doctor` adds `suggestions` only when this scan shows the evidence. A window under seven days never treats a quiet MCP server as unused. These suggestions name candidates. Measure latency, context size, or token use after a change.

- **Unused MCP server.** Seven days with no attributed calls marks a server for review. That record does not show the server prompt cost or later need. Disable one server, keep a backup, and measure `main_cold_start_avg_context_tokens`.
- **Hook dispatcher.** Four or more configured hook commands are a review candidate. Combine commands only when they share one event and one matcher. Verify that `Read` is unhooked before a p50 comparison. Measure the same hooked tool before and after. `hook_latency_p50_ms` describes all hook commands together.
- **Quiet Stop hook (`quiet-stop-hook`).** Review these hooks only with observed Claude Code coverage, at least seven days, 100 or more Stop/SubagentStop runs and zero Stop blocks. PreToolUse denials do not count. Keep safety and approval controls in place. Check for context injection or logging. With approval, back up settings, test one optional change and verify both behavior and `hook_latency_p50_ms`.
- **Unused skills / startup bloat (`unused-skills`).** Seven days with 10 or more uncalled skills, or an observed startup listing of 50 or more skills on turn 1, marks skills/commands for review. Check `~/.claude/skills/`, `~/.claude/commands/`, `~/.agents/skills/`, and `enabledPlugins`. Move unused directories to a private archive folder outside every discovery path, with a restore `MANIFEST.json` (never hard-delete), then test the affected skill or command and compare one fresh main thread.
- **Oversized long-lived threads (`long-thread`).** When the largest active session transcripts total 200 MB or more, `cache_read_per_tool` is usually high. Rotate coordinator threads onto a fresh handoff and, on Claude Code, consider capping `modelSettings.<model>.autoCompactWindow` (for example `300000`) in `settings.json`.
- **Rules budget.** When the rules file is over its line budget, keep the active file inside the budget. Move rarely needed notes out of that file. A later lookup uses tokens on the turns that need those notes. The line count shows a budget overrun.

These cuts stay suggestions. The doctor does not edit configuration.

## Checks the doctor does not score

- **Allow list.** Count `permissions.allow` yourself. Remove one stale entry. Keep every deny rule. The doctor does not read allow-list text.
- **Old transcripts.** After you confirm you do not need to resume them, move transcript files older than seven days out of the live project tree. Disk size is not comparable in `delta`.
- **Helper sessions.** A helper started with `--no-session-persistence` leaves no transcript. A drop in session count after that change is not, by itself, less work.
