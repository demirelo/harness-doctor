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
- **Zero deps, zero network, zero writes by default:** Harness Doctor uses only the Python 3.10+ standard library. An [AST check](tests/test_privacy_and_install.py) guards against network calls and command execution. Aggregate reports omit prompt, command, and result text.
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

`install-skill.sh` symlinks the skill and CLI into this cloned folder, so keep the clone in place (move or delete it and the install breaks). Once installed, ask your agent to **run `harness-doctor`** ([`SKILL.md`](SKILL.md)). On Windows, run `python scripts/harness-doctor`.

## Which repeated steps could become a tool?

From the project directory, run these checks on existing Claude Code and Codex logs.

```sh
harness-doctor repeats --project .
harness-doctor repeats --project . --by family --search 'python3 -c' --reveal
```

The first check ranks identical commands and scripts seen in at least two sessions over seven days. The second finds variants of inline Python and shows where to check the calls and results locally. Compare two examples before you automate a step. If both scripts check the same files against the same rules, a small validator may help. Two unrelated scripts that use Python need separate review.

[Graham Helton’s Atel](https://github.com/grahamhelton/atel) inspired this workflow. Harness Doctor reads existing logs without installing hooks or creating a telemetry database.

## One-prompt setup audit

Paste this into Claude Code, Codex, or Antigravity to audit and clean up your setup in two safe turns (read-only plan first, then apply after you approve):

```text
Audit my local coding-agent setup (Claude Code, Codex, Gemini/Antigravity, or whichever harnesses exist on this machine) for context bloat, cold-start overhead, tool friction, hook latency, and disk waste. Stay strictly read-only. Do NOT edit, disable, move, or delete anything until I approve your ranked plan.

1. Measure before touching anything:
   - If `harness-doctor` is installed, run `harness-doctor doctor --window 7d --errors` (the text report prints every finding and all `Suggested cuts`) and `harness-doctor sessions --window 7d --sort context_share --limit 10`. Do not use `--json --full`: its output is large.
   - If it is not installed, ask before cloning https://github.com/demirelo/harness-doctor (zero deps, offline). Otherwise inspect user/project config files and bounded file metadata (names, sizes, dates) only. Do not open raw transcripts.
2. Report baseline numbers for:
   - Context and long threads: average/p95 context, session transcripts totaling >= 200 MB, and on Claude Code `modelSettings.<model>.autoCompactWindow` in `settings.json`.
   - Cold-start load: configured vs called MCP servers and skills, Claude `enabledPlugins`, legacy `~/.claude/commands/`, and shared `~/.agents/skills/`.
   - Rules files (`CLAUDE.md` / `AGENTS.md` / `GEMINI.md` over 100 lines) and hooks: count, whether `Read` is unhooked, and slow `Stop` hooks. A `statusLine` command is a status-bar setting, not a hook; time it separately.
   - Automated CLI helpers. Claude Code (`claude -p`): `--no-session-persistence`, a minimal `--tools` list, `--strict-mcp-config`, and `--setting-sources`. Codex (`codex exec`): `--ephemeral`. Review each helper's required tools, settings, servers, and resume behavior before proposing a flag.
   - Tool friction, hook denials, and stale worktrees, fixtures, and transcripts.
3. Output a ranked plan with a rollback for each cut: back up each config file, and move archived skills/commands/files to a private archive folder outside every discovery path, with a restore `MANIFEST.json` (never `rm -rf`). Remove stale worktrees only with `git worktree remove` (never `mv`), and skip any worktree with uncommitted or unpushed work. After I approve, apply only the chosen cuts. Then test the specific capability each cut affects (for example, run the helper, invoke the skill, or trigger the hook), run a one-turn cold-start smoke test, and verify with per-turn/per-tool ratios (not raw session totals, because disabled persistence hides helper runs). Report any observation you could not make.
```

## Commands

| Command | What it does |
| --- | --- |
| `harness-doctor doctor` | Provider table, consumption pace, top findings, `Suggested cuts`, top threads, and cold-start inventory. Add `--window 7d`, `--errors`, `--json`, `--full`, `--calibrate`, `--save`, or `--html PATH`. |
| `harness-doctor sessions` | Rank active threads by `context`, `max_context`, `context_share`, `cache`, `friction`, `errors`, `disk`, or `turns`. |
| `harness-doctor delta --at YYYY-MM-DD --days 7` | Single-pass before/after comparison across full UTC days (add `--metric NAME` and `--html PATH`). |
| `harness-doctor repeats --project .` | Rank repeated inputs by session count. Use `--by family` for variants, `--search TEXT` for a literal match, or `--reveal` for local file and line references. |

## Reversible cuts surfaced automatically

- **`unused-mcp`** — configured MCP servers with zero attributed calls over 7 days.
- **`unused-skills`** — 10+ uncalled skills over 7 days, or 50+ observed turn-1 skills across `~/.claude/skills`, `~/.claude/commands`, `~/.agents/skills`, and `enabledPlugins`.
- **`hook-dispatcher`** — 4+ configured hook commands that can be consolidated per event/matcher (keeping `Read` unhooked).
- **`quiet-stop-hook`** — 100+ Stop/SubagentStop hook runs with 0 blocks over 7 days and observed Claude Code coverage. Preserve safety and approval controls.
- **`rules-index`** — rules files exceeding `--max-rule-lines` (default `100`).
- **`long-thread`** — largest active session transcripts totaling `>= 200 MB` (recommending fresh handoffs and `autoCompactWindow` on Claude Code).

## Docs & License

- [Technical reference](docs/reference.md) — JSON/HTML contract, calibration math, provider accounting, and `delta` verdict rules
- [Scan benchmarks](experiments/001-offline-scans.md) — reproducible synthetic inputs, results and tradeoffs
- [Candidate methods](primitives/README.md) — step-by-step reversible cuts and CLI helper isolation flags
- [Skill definition](SKILL.md) · [Baseline experiment](experiments/000-baseline-telemetry.md) · [Changelog](CHANGELOG.md) · [MIT License](LICENSE)
