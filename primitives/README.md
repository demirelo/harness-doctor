# Candidate methods

Test one reversible change at a time. Choose a primary metric and compare seven-day windows. Check coverage and workload in both windows.

## Isolate an ephemeral Claude helper

For a trusted, self-contained prompt that needs no project configuration, try this invocation.

```sh
claude --bare -p --no-session-persistence 'Summarize the supplied text in five lines.' < input.txt
```

Check that the helper has the instructions and tools it needs. A helper that skips session persistence may leave no transcript for Harness Doctor. Measure its output quality and turnaround separately. [Claude Code CLI flags](https://code.claude.com/docs/en/cli-reference)

## Test a shorter handoff

Rank sessions with `harness-doctor sessions --sort context_share`. Check the model context capacity and whether completed work fills the current thread. Run a bounded task in a fresh thread with a short handoff. Keep the old thread available. Track `p95_context_tokens` and review task quality.

## Test one user-level configuration change

Run `harness-doctor doctor --json`. Use the cold-start finding and inventory to choose one rule, optional hook, MCP server, or skill to review. A zero-use observation only describes the scan window. Check ownership, references, and rollback before removing an item. Work from a backup and change one setting.

Track `main_cold_start_avg_context_tokens` or `main_cold_start_avg_cache_write_tokens` if the change targets starting context. Record when you made the change and follow the report's verification command after the full after window.
