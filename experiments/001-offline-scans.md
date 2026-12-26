# Offline scan measurements

A full CLI diagnosis of one synthetic Codex turn with **6,000 primary usage records followed by 6,000 delayed fallbacks** took **19.930 s before and 1.415 s after** (14.08× by median). All six runs produced identical 2,888-byte compact JSON. With the same responses interleaved, the gain was 2.03×. On a 355-file mixed history the medians were 4.132 s and 3.477 s (1.19×). The backlog is a stress test. Its frequency in real histories is unknown.

## Results

Linux x86-64, CPython 3.12.16. The original is `b25a061` and the revised runtime is `54cb9b3`. The driver launches `scripts/harness-doctor` in a fresh process with the same interpreter for each version, one subprocess at a time, alternating order. Each number is a median of three runs per checkout, except for the seven-run small ranking check. Time includes startup, imports, discovery, reading, reconciliation, reporting, output and any requested save. It excludes fixture generation, comparison and cleanup.

| Workload | Command | Original seconds | Revised seconds | Peak MiB, original → revised | Stdout bytes, both |
| --- | --- | ---: | ---: | ---: | ---: |
| Small | doctor | 0.627 | 0.585 | 22.6 → 22.6 | 7,850 |
| Mixed | doctor | 4.132 | 3.477 | 24.7 → 24.6 | 5,709 |
| Interleaved (`long`) | doctor | 5.408 | 2.666 | 24.1 → 23.8 | 2,888 |
| Delayed | doctor | 19.930 | 1.415 | 24.0 → 24.9 | 2,888 |
| Primary only | doctor | 1.621 | 2.203 | 24.0 → 24.3 | 2,848 |
| Small | sessions | 0.835 | 0.788 | 16.9 → 16.8 | 14,254 |
| Mixed | sessions | 6.269 | 2.681 | 24.9 → 22.7 | 27,787 |
| Many short | sessions | 7.450 | 6.965 | 45.6 → 25.8 | 27,200 |
| Many short | doctor with save | 12.446 | 6.193 | 91.3 → 45.6 | 5,758 |

For the delayed case the three original runs took 13.707, 29.043 and 19.930 s. The three revised runs took 3.012, 1.415 and 1.348 s. Timing varied considerably on this shared host. The primary-only median regressed, with ranges of 1.195–1.687 s and 1.175–3.088 s. The index costs extra memory for unpaired records. Treat differences with overlapping ranges cautiously. We did not flush filesystem caches. Peak resident memory from `wait4` can include a floor from the parent before process replacement, especially for small inputs.

## Why this design

The original Codex turn lookup scanned earlier records even if they were already paired or from the same stream. A simpler alternative kept separate dictionaries of unpaired primary and fallback records per turn and searched only the opposite dictionary. That still scans the backlog for each delayed result. The selected index also looks up token signatures and distinguishes anonymous responses. It keeps just one object per singleton bucket and uses ordered dictionaries for collisions, preserving the newest eligible match and the single-candidate fallback. Response-ID and cumulative-checkpoint rules still apply.

A separate three-way test compared the matching strategies before the last startup optimization (`19f9cdb`, same index). On the delayed case, the original, simpler alternative and indexed version took 18.423, 13.362 and 2.348 s respectively. On interleaved records the simpler alternative was faster at 5.895 s versus 6.872 s indexed and 8.543 s original. These are independent measurements. The difference between runs cannot be attributed to startup changes alone.

Session ranking computes the selected sort value first and builds complete rows for winners. It still retains normalized sessions, sorts their keys and infers model capacity across the entire scan. On 3,000 short sessions the simpler alternative built every row without daily or provider summaries. It used 43.3 MiB versus 26.1 MiB for ranking before row construction in the three-way test. After a small-input check showed higher launch times, the CLI began loading inventory only for diagnoses and the HTML renderer only for requested HTML output.

A new snapshot streams into the existing private staging file before atomic publication. On 3,000 short histories the revised CLI cut peak memory by 50% for a new save and by 43% for session ranking. The save benchmark includes the write and sync. Replacing a snapshot also requires reading and validating the existing file, which this test does not time.

## Reproduce

Use a POSIX host with Python 3.10+ and `os.wait4`. From a checkout containing these changes, choose a fresh path for the original. The driver accepts additional trusted checkout paths before the flags to compare other implementations.

```sh
git worktree add --detach ../harness-base b25a061
python3 experiments/benchmark_scans.py ../harness-base . --runs 3 --command doctor --case delayed --case long --case mixed --case small --case primary
python3 experiments/benchmark_scans.py ../harness-base . --runs 7 --command sessions --case small
python3 experiments/benchmark_scans.py ../harness-base . --runs 3 --command sessions --case mixed --case short
python3 experiments/benchmark_scans.py ../harness-base . --runs 3 --command save --case short
```

All inputs are generated in temporary homes. No real logs or configuration are required. Each command uses `--window 7d --until 2026-01-01T00:00:00Z --json`. The diagnosis uses `doctor --errors`, the ranking uses `sessions --sort context_share --limit 10`, and the save adds `--save` to the diagnosis. Single-provider cases select Codex explicitly. The driver checks observed coverage, output counts and the compact budget. It compares stdout byte for byte and checks the entire saved snapshot except its top-level `generated_at` line. The synthetic salt is fixed. Compare outputs within one invocation because temporary paths and the date used for verification advice can vary.

| Case | Files | Responses | Construction |
| --- | ---: | ---: | --- |
| `small` | 5 | 30 | Two Claude Code, two Codex and one Antigravity file. |
| `mixed` | 355 | 10,262 | 214 Claude Code, 138 Codex and 3 Antigravity files, each with 17, 47 and 46 responses respectively. The mix approximates the [published aggregate](000-baseline-telemetry.md). |
| `short` | 3,000 | 9,000 | Three responses per file across the three providers. |
| `long` | 1 | 6,000 | One Codex turn, each primary immediately followed by a fallback. |
| `delayed` | 1 | 6,000 | The same work with all fallbacks delivered at the end. |
| `primary` | 1 | 6,000 | Distinct Codex turn IDs, primary records only. |
| `repeated` | 1 | 6,000 | Optional edge case with a delayed batch of identical usage signatures. |

Each response has one completed tool call. Fixtures include failures, cache reads, subagents in multi-file histories and synthetic quota samples. They approximate counts and ordering. Real-world sizes and model mixes may differ.
