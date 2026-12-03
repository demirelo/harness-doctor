# Experiment title

- Date and change under test
- Providers and primary metric
- Expected practical effect and secondary metrics
- Change and rollback steps

## Measurement

Record the exact UTC bounds, coverage, and observation counts for both windows. Compare adjacent windows or two saved schema 0.3 snapshots.

```sh
./scripts/harness-doctor delta --at YYYY-MM-DD --days 7 --metric friction_rate
```

## Result

Record the primary verdict, daily noise band, workload differences, and the decision. Share only sanitized aggregates. Treat a threshold crossing as an observation and document other changes that could account for it.
