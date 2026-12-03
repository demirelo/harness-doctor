# Local baseline and A/A split

## 24-hour baseline

The scan observed all three providers from 2026-12-01 23:20:42 to 2026-12-02 23:20:42 UTC. It scanned 382 of 3,424 matched files and skipped 3,042 stale files. It reported zero unreadable files, parse warnings, and invalid timestamps.

| Provider | Threads | Turns | Completed tools | Pending at cutoff | Tool errors | Harness friction | Agent or environment |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Claude Code | 214 | 3,566 | 6,919 | 0 | 641 | 4 (0.058%) | 196 (2.83%) |
| Codex | 138 | 6,552 | 6,023 | 1 | 73 | 0 (0.000%) | 56 (0.93%) |
| Antigravity | 3 | 137 | 207 | 5 | 4 | 0 (0.000%) | 2 (0.97%) |
| Overall | 355 | 10,255 | 13,149 | 6 | 718 | 4 (0.030%) | 254 (1.93%) |

The scan observed 252 main-thread cold starts and 96 subagent cold starts. Main-thread cold starts averaged 62,956 context tokens. Across measured turns, context averaged 133,057 tokens, p95 was 235,233 tokens, and cache reads accounted for 96.43% of prompt context. Median tool turnaround was 88 ms across 13,133 usable samples. Claude Code recorded 23 standalone API errors.

Claude Code main-thread cold starts averaged 67,796 tokens against a 45,000-token threshold. The user inventory estimated 1,701 rule tokens, 2,681 Claude skill description tokens, and 3,845 shared skill description tokens. Their combined estimate was 12.1% of the cold-start average. The inventory counted two MCP servers and did not measure the size of their tool schemas. Because measured user-level files explained under 25% of cold-start tokens, the finding proposed inspecting cold-start sources outside user rules (MCP tool schemas, plugins, and project config). Codex averaged 128,571 cache-read tokens per completed call against a 100,000-token threshold.

The same 24-hour window at `fbe4acf` shows the effect of reconciling Codex usage records. Completed tool calls held at 6,023 for Codex and 13,149 overall.

| Metric | Before the fix | After the fix |
| --- | ---: | ---: |
| Codex turns | 8,430 | 6,552 |
| Codex cache-read tokens | 1,050,297,856 | 774,385,536 |
| Codex cache-read tokens per completed call | 174,381.18 | 128,571.40 |
| Overall turns | 12,133 | 10,255 |
| Overall cache-read tokens | 1,591,640,971 | 1,315,728,651 |
| Overall cache-read tokens per completed call | 121,046.54 | 100,063.02 |

A separate rolling 24-hour terminal scan took 3.78 seconds. Compact JSON used 5,805 UTF-8 bytes and compact JSON with error attribution used 7,052 bytes, including newlines.

## Seven-day A/A comparison

This retrospective check used adjacent UTC windows and the same provider selection, with no planned intervention.

```sh
./scripts/harness-doctor delta --at 2026-11-25 --days 7 --metric friction_rate
```

- Before UTC `[2026-11-18 00:00, 2026-11-25 00:00)`
- After UTC `[2026-11-25 00:00, 2026-12-02 00:00)`
- Both windows had observed coverage and a full seven days.

| Primary friction row | Before rate and completions | After rate and completions | Qualifying full days before / after | Verdict |
| --- | ---: | ---: | ---: | --- |
| Overall | 0.0218% (11 / 50,463) | 0.0548% (24 / 43,798) | 7 / 7 | Within noise |
| Claude Code | 0.0282% (11 / 39,000) | 0.0695% (23 / 33,094) | 7 / 7 | Within noise |
| Codex | 0.0000% (0 / 9,108) | 0.0000% (0 / 10,067) | 7 / 7 | Within noise |
| Antigravity | 0.0000% (0 / 2,355) | 0.1570% (1 / 637) | 4 / 5 | Insufficient data |

Overall friction rose by 0.0330 percentage points, within the 0.0000% to 0.0703% baseline daily band and below the two-point floor. The pooled result had **zero moved rows**. Sixteen overall exploratory rows stayed within noise, and two disk rows were incomparable.

Three provider-level exploratory rows moved. Antigravity had zero moved rows.

| Provider | Moved metric | Before | After | After-days beyond baseline edge |
| --- | --- | ---: | ---: | ---: |
| Claude Code | Average context tokens | 354,430.11 | 268,987.26 | 4 / 7 |
| Claude Code | p95 tool latency | 7,838.80 ms | 2,676.15 ms | 6 / 7 |
| Codex | Median tool latency | 189.50 ms | 132.50 ms | 7 / 7 |

These moves occurred without a planned intervention. They show how workload or operating conditions can move exploratory rows. The deletion trial for the launch demo remains pending.
