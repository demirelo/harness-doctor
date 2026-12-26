# Offline scan measurements

The revised CLI took **0.226 s instead of 2.917 s** for a synthetic Codex turn with 6,000 primary records followed by 6,000 delayed fallbacks. This 12.9× result applies to a large backlog. With the same work interleaved, the gain was 4.6×. Across 355 mixed files the diagnosis took 0.335 s instead of 0.345 s. How often large backlogs occur in real histories is unknown.

## Full CLI comparison

macOS on arm64 with CPython 3.13.1. Each cell gives median seconds for the original (`b25a061`) → revised CLI. Four fresh subprocesses per command per version, rotating the order of four checkouts. They cover the original, a simpler search with all other changes, the earlier eager index and the final implementation. Each run includes startup, discovery, parsing, reconciliation, reporting, output and any requested save. Setup, output comparison and cleanup are outside the timer. We did not flush filesystem caches. Peak RSS from `wait4` can include the memory of the launching process before exec, especially for small inputs.

| Workload | Diagnosis | Top 10 sessions | Diagnosis with new snapshot |
| --- | ---: | ---: | ---: |
| `small` | 0.081 → 0.076 | 0.080 → 0.075 | 0.081 → 0.077 |
| `mixed` | 0.345 → 0.335 | 0.341 → 0.283 | 0.354 → 0.355 |
| `short` | 0.498 → 0.500 | 0.525 → 0.414 | 0.546 → 0.623 |
| `long` | 1.028 → 0.225 | 1.027 → 0.203 | 1.031 → 0.229 |
| `delayed` | 2.917 → 0.226 | 2.965 → 0.203 | 2.916 → 0.228 |
| `primary` | 0.188 → 0.183 | 0.184 → 0.162 | 0.186 → 0.181 |
| `grouped` | 0.187 → 0.182 | 0.185 → 0.160 | 0.185 → 0.180 |
| `repeated` | 2.665 → 0.232 | 2.704 → 0.211 | 2.653 → 0.229 |

### Tradeoffs

- The apparent primary-only regression in the [earlier Linux trial](#earlier-linux-trial) did not reproduce on this host. In a six-run pilot on distinct turns, the original and the first revision took 0.185 and 0.183 s. The revised code stores single records directly and indexes signatures only when the opposite stream searches a backlog. This avoids indexing even when several primary records share one turn. The full comparison measured 35.5 → 34.5 MiB peak RSS for distinct turns and 35.1 → 34.7 MiB for grouped turns. Treat small timing and memory differences cautiously.
- The delayed case used 37.2 → 36.6 MiB. The new lookup retains extra structures for a searched backlog. Ranking 3,000 short sessions used 61.7 → 36.4 MiB. Streaming a new snapshot for those sessions used 81.4 → 61.5 MiB but added 0.077 s (14%). Replacing an existing snapshot also reads and validates the previous file. This test measures a fresh save.
- Every command produced matching stdout across the implementations on these inputs, including 2,888-byte compact diagnoses of delayed records. Snapshot comparisons omit only the top-level generation time. The intentional quota-window and incomplete-coverage advice corrections have separate tests.

### Simpler alternative

The same experiment also compared the two lookups while holding the rest of the revised CLI constant. The alternative keeps a dictionary of unpaired records for each turn and stream, scans the opposite stream and drops matches before their fields change. Both implementations avoid walking already paired records. The index also avoids repeatedly scanning pending records for a matching signature. Both prefer response IDs, then the newest compatible signature by registration order, then a sole compatible record. Checkpoints and adjacency still apply.

Four runs per command gave the following medians in seconds, simpler search → indexed lookup. For delayed records the index was 8.7× faster on diagnosis. With repeated signatures it was 7.3× faster. Diagnosis medians for primary-only records differed by at most 1 ms.

| Workload | Diagnosis | Top 10 sessions | Diagnosis with new snapshot |
| --- | ---: | ---: | ---: |
| `small` | 0.075 → 0.076 | 0.074 → 0.075 | 0.078 → 0.077 |
| `mixed` | 0.342 → 0.335 | 0.292 → 0.283 | 0.360 → 0.355 |
| `short` | 0.493 → 0.500 | 0.419 → 0.414 | 0.647 → 0.623 |
| `long` | 0.228 → 0.225 | 0.206 → 0.203 | 0.230 → 0.229 |
| `delayed` | 1.960 → 0.226 | 1.965 → 0.203 | 1.958 → 0.228 |
| `primary` | 0.184 → 0.183 | 0.162 → 0.162 | 0.183 → 0.181 |
| `grouped` | 0.182 → 0.182 | 0.160 → 0.160 | 0.183 → 0.180 |
| `repeated` | 1.690 → 0.232 | 1.692 → 0.211 | 1.692 → 0.229 |

The signature index uses ordered dictionaries when multiple records share a bucket. Removing the newest record keeps the next newest accessible without rescanning holes from earlier deletions. Primary-only turns never build these buckets. These measurements cover explicit turn IDs. They do not establish a complexity bound for all checkpoint reconciliation or for the rest of the program.

## Earlier Linux trial

The earlier revised implementation built signature views for every pending record. On a shared Linux x86-64 host with CPython 3.12.16, three runs per checkout gave 19.930 → 1.415 s for delayed records but 1.621 → 2.203 s for primary-only records. The latter ranges overlapped (1.195–1.687 and 1.175–3.088 s). A separate trial reversed that ordering. This motivated the primary-only checks above. The Linux trial used the earlier implementation, so the difference between those times and the macOS results cannot isolate the effect of the code change.

In a separate parser-only comparison on the Mac, we shuffled the execution order of 20 passes over predecoded inputs. Two identical copies of the original served as timing controls. For 6,000 distinct turns they took 46.7 and 47.3 ms, the eager index took 49.6 ms and the revised parser took 46.5 ms. Peak traced allocations in a separate pass were 4.98 MB original, 5.70 MB eager and 4.45 MB revised. For 6,000 grouped records they were 4.41, 5.67 and 4.53 MB respectively. Traced Python allocations exclude input creation and differ from process RSS.

## Reproduce

Use a POSIX host with Python 3.10+ and `os.wait4`. From a checkout containing these changes, choose a fresh path for the original. The driver accepts additional trusted checkout paths before the flags to compare other implementations.

```sh
git worktree add --detach ../harness-base b25a061
python3 experiments/benchmark_scans.py ../harness-base . --runs 4 --command doctor --command sessions --command save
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
| `grouped` | 1 | 6,000 | Five primary records per Codex turn, no fallbacks. |
| `repeated` | 1 | 6,000 | A delayed batch of identical usage signatures. |

Each response has one completed tool call. Fixtures include failures, cache reads, subagents in multi-file histories and synthetic quota samples. They approximate counts and ordering. Real-world sizes and model mixes may differ.
