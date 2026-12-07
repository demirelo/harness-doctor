<div align="center">
  <img src="assets/icon.svg" width="56" height="56" alt="Harness Doctor">
  <h1>Harness Doctor</h1>
  <p><strong>100% offline, privacy-preserving check-up for coding agents.</strong></p>
  <p>Diagnose context bloat, tool friction, and cold-start overhead across <strong>Claude Code</strong>, <strong>Codex</strong>, and <strong>Antigravity</strong> — then test one reversible cut and verify the result.</p>
  <p>
    <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-2563eb.svg" alt="MIT License"></a>
    <img src="https://img.shields.io/badge/python-3.10%2B-2563eb.svg" alt="Python 3.10+">
    <img src="https://img.shields.io/badge/dependencies-zero%20(stdlib%20only)-10b981.svg" alt="Zero Dependencies">
    <img src="https://img.shields.io/badge/network-100%25%20offline-10b981.svg" alt="100% Offline">
  </p>
</div>

<p align="center">
  <img src="assets/banner-doctor.svg" width="100%" alt="Harness Doctor report preview with collapsed detail drawers and suggested cuts">
</p>

## Why Harness Doctor?

Agent setups degrade through **additive bias** — every rule, hook, skill, plugin, or MCP server stays forever until cold starts balloon, caches thrash, and shell guards stall work. Harness Doctor turns tuning into a measured loop: **measure → diagnose → test one reversible cut → verify**.

- **Built for humans and agents:** Fast triage table + zero-script offline `--html` report for you; compact `< 8 KB` JSON (`harness-doctor.diagnosis/1`) for your agent.
- **Zero deps, zero network, zero writes by default:** Python 3.10+ stdlib only, strict privacy redaction (never reads/emits prompts, replies, commands, or secrets), verified by an [AST gate](tests/test_privacy_and_install.py).
- **Signal over noise:** Splits harness friction from normal work errors and verifies changes with full-UTC-day 7-day `delta` bands.

<p align="center">
  <img src="assets/loop-architecture.svg" width="100%" alt="Measure, diagnose, test, and verify loop">
</p>

## Quickstart

```sh
git clone https://github.com/demirelo/harness-doctor.git
cd harness-doctor
./scripts/harness-doctor doctor --window 7d --errors
./scripts/install-skill.sh
```

Once installed, ask your agent to **run `harness-doctor`** ([`SKILL.md`](SKILL.md)). On Windows, run `python scripts/harness-doctor`.

## One-prompt setup audit

Paste this into Claude Code, Codex, or Antigravity to audit and clean up your setup in two safe turns (read-only plan first, then apply after you approve):

```text
Audit my local coding-agent setup (Claude Code, Codex, Gemini/Antigravity, or whichever harnesses exist on this machine) for context bloat, cold-start overhead, tool friction, hook latency, and disk waste — strictly read-only first. Do NOT edit, disable, or delete anything until I approve your ranked plan.

1. Measure before touching anything:
   - If `harness-doctor` is installed, run `harness-doctor doctor --window 7d --json --full --errors` (and `harness-doctor sessions --sort context_share`).
   - If not installed, offer to clone https://github.com/demirelo/harness-doctor (zero deps, offline) — or inspect the last 7–30 days of local transcripts and user/project configs directly.
2. Report baseline numbers across:
   - Context & runaway threads (avg/p95 context, threads >= 200 MB, Claude `modelSettings.<model>.autoCompactWindow` and `advisorModel`).
   - Cold-start bloat (configured vs called MCP servers, skills, `enabledPlugins`, legacy `~/.claude/commands/`, and `~/.agents/skills/`).
   - Rules files (`CLAUDE.md` / `AGENTS.md` / `GEMINI.md` > 100 lines), hooks (count, unhooked `Read`, slow `statusLine`/`Stop` hooks), and automated CLI scripts (`claude -p` / `codex exec` missing `--no-session-persistence`, minimal `--tools`, `--strict-mcp-config`, `--setting-sources ""`).
   - Tool friction, hook denials, and stale worktrees/fixtures/transcripts.
3. Output a ranked, 100% reversible plan (config backups + `mv` to an archive folder with a rollback `MANIFEST.json` or Trash — never `rm -rf`). After I approve, apply the chosen cuts, run a 1-turn cold-start smoke test, and verify using per-turn/per-tool ratios (never raw session totals when `--no-session-persistence` hides helper runs).
```

## Commands

| Command | What it does |
| --- | --- |
| `harness-doctor doctor` | Provider table, consumption pace, top findings, `Suggested cuts`, top threads, and cold-start inventory. Add `--window 7d`, `--errors`, `--json`, `--full`, `--calibrate`, `--save`, or `--html PATH`. |
| `harness-doctor sessions` | Rank active threads by `context`, `peak`, `context_share`, `cache_per_tool`, `friction`, `errors`, `disk`, or `turns`. |
| `harness-doctor delta --at YYYY-MM-DD --days 7` | Single-pass before/after comparison across full UTC days (add `--metric NAME` and `--html PATH`). |

## Reversible cuts surfaced automatically

- **`unused-mcp`** — configured MCP servers with zero attributed calls over 7 days.
- **`unused-skills`** — 10+ uncalled skills over 7 days, or 50+ observed turn-1 skills across `~/.claude/skills`, `~/.claude/commands`, `~/.agents/skills`, and `enabledPlugins`.
- **`hook-dispatcher`** — 4+ configured hook commands that can be consolidated per event/matcher (keeping `Read` unhooked).
- **`rules-index`** — rules files exceeding `--max-rule-lines` (default `100`).
- **`long-thread`** — active transcripts `>= 200 MB` (recommending fresh handoffs and `autoCompactWindow` on Claude Code).

## Docs & License

- [Technical reference](docs/reference.md) — JSON/HTML contract, calibration math, provider accounting, and `delta` verdict rules
- [Candidate methods](primitives/README.md) — step-by-step reversible cuts and CLI helper isolation flags
- [Skill definition](SKILL.md) · [Baseline experiment](experiments/000-baseline-telemetry.md) · [Changelog](CHANGELOG.md) · [MIT License](LICENSE)
