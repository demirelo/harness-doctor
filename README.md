<div align="center">
  <img src="assets/icon.svg" width="56" height="56" alt="Harness Doctor">
  <h1>Harness Doctor</h1>
  <p><strong>A 100% offline, strictly privacy-preserving local check-up for coding agents.</strong></p>
  <p>Diagnose context bloat, tool friction, and cold-start overhead across <strong>Claude Code</strong>, <strong>Codex</strong>, and <strong>Antigravity</strong> — then test one reversible change and measure the result.</p>
  <p>
    <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-2563eb.svg" alt="MIT License"></a>
    <img src="https://img.shields.io/badge/python-3.10%2B-2563eb.svg" alt="Python 3.10+">
    <img src="https://img.shields.io/badge/dependencies-zero%20(stdlib%20only)-10b981.svg" alt="Zero Dependencies">
    <img src="https://img.shields.io/badge/network-100%25%20offline-10b981.svg" alt="100% Offline">
  </p>
</div>

<p align="center">
  <img src="assets/banner-doctor.svg" width="100%" alt="Harness Doctor report preview with collapsed detail drawers">
</p>

## Why Harness Doctor?

Most coding-agent setups degrade through **additive bias**: every post, paper, or failure adds another rule, hook, skill, or MCP server until cold starts balloon, prompt caches thrash, and tool friction creeps up.

Harness Doctor flips that loop around: **measure → diagnose → test one reversible change → prune what fails**.

- **Built for both you and your agent:** `doctor` prints a fast, scannable triage table for humans and emits a compact `< 8 KB` JSON contract (`harness-doctor.diagnosis/1`) so Claude Code, Codex, or Antigravity can read the diagnosis in one step, inspect the culprit, and propose one reversible fix.
- **Separates harness friction from normal work.** Tool failures such as shell parser blocks and hook denials contribute to friction. Nonzero process exits inside Codex code-mode wrappers have their own counts.
- **Seven-day comparisons:** `delta --at` requires full UTC days and a strict majority of qualifying after-days to cross the baseline band. Normal workload changes can also meet these rules.

<p align="center">
  <img src="assets/loop-architecture.svg" width="100%" alt="Measure, diagnose, test, and verify loop">
</p>

## Quickstart

Requires Python 3.10 or later (standard library only, zero external packages).

```sh
git clone https://github.com/demirelo/harness-doctor.git
cd harness-doctor
./scripts/harness-doctor doctor
./scripts/harness-doctor doctor --json
```

The original baseline experiment recorded 355 threads, 10,255 turns, and 13,149 completed tool calls in 24 hours. Codex averaged 128,571 cache-read tokens per completed call after usage reconciliation. The seven-day A/A comparison found zero overall moves and three provider-level moves. [Baseline experiment](experiments/000-baseline-telemetry.md)

- **Reads** local transcripts and supported user, plugin, and project configuration.
- **Writes** a private `0600` snapshot when you use `doctor --save` (creating a salt if needed), a private `0600` thresholds/baseline file when you pass `--calibrate` or `--set`, or a private `0600` offline HTML report when you pass `--html PATH` on `doctor` or `delta` without creating a salt file. Plain `doctor` writes nothing.
- **Keeps content private.** All modes omit prompts, replies, command text, thread titles, and credential values. Redacted output uses salted aliases for private identifiers. It can include public model IDs, built-in tool names, and fixed diagnostic labels.
- **Runs offline** without third-party packages. Verify the [zero-network and zero-exec AST test](tests/test_privacy_and_install.py) with `python3 -W error -m unittest tests.test_privacy_and_install.StaticPrivacyTests.test_runtime_ast_has_zero_network_and_zero_exec`.

## Install the skill

```sh
./scripts/install-skill.sh
```

The POSIX installer links runtime files into `~/.agents/skills` and `~/.claude/skills` when the Claude home exists. Set `CLAUDE_CONFIG_DIR` to select a different Claude home. Set `CODEX_HOME` to install an additional copy under its `skills/` directory. The installer also links into `~/.gemini/config/skills` when `~/.gemini/config` or `~/.gemini/antigravity` exists. It links the CLI into `~/.local/bin` and protects unmanaged targets unless you pass `--force`. Inventory counts a shared skill once, including legacy installs that link to the same `SKILL.md`. [Codex skill locations](https://learn.chatgpt.com/docs/build-skills)

On Windows, run `python scripts/harness-doctor`. Use `python3 -B -m harness_doctor` if you prefer to run the module without writing bytecode.

Once installed, ask your agent to **run `harness-doctor`** (defined in [`SKILL.md`](SKILL.md)).

### One-prompt setup audit

Prefer a single copy-pasteable prompt you can drop into Claude Code, Codex, or Antigravity (works with `harness-doctor` installed, or falls back to direct local transcript/config inspection):

```text
Audit my local coding-agent setup (Claude Code, Codex, Gemini/Antigravity, or whichever harnesses exist on this machine) for context bloat, cold-start overhead, tool friction, hook latency, and disk waste — strictly read-only first. Do NOT edit, disable, or delete anything until I approve your ranked plan.

1. Measure before touching anything:
   - If `harness-doctor` is installed, run `harness-doctor doctor --window 7d --json --full --errors` (and `harness-doctor sessions --sort context_share`).
   - Otherwise, inspect the last 7–30 days of local transcripts and user/project config files.
2. Report baseline numbers across:
   - Context & runaway threads (avg/p95 context, threads >= 200 MB, Claude `modelSettings.<model>.autoCompactWindow` and `advisorModel`).
   - Cold-start bloat (configured vs called MCP servers, skills, `enabledPlugins`, legacy `~/.claude/commands/`, and `~/.agents/skills/`).
   - Rules files (`CLAUDE.md` / `AGENTS.md` / `GEMINI.md` over 100 lines), hooks (count, unhooked `Read`, slow `statusLine`/`Stop` hooks), and automated CLI scripts (`claude -p` / `codex exec` missing `--no-session-persistence`, minimal `--tools`, `--strict-mcp-config`, `--setting-sources ""`).
   - Tool friction, hook denials, and stale worktrees/fixtures/transcripts.
3. Output a ranked, 100% reversible plan (backups + `mv` to an archive folder or Trash, never `rm -rf`) with per-turn/per-tool verification metrics — and wait for my approval.
```

## Read your report

| Command | Use |
| --- | --- |
| `doctor` | Read the provider table, consumption pace, up to three findings, top threads, and configuration inventory. Add `--errors` for error attribution, `--calibrate` or `--set SPEC` for personal thresholds, `--max-rule-lines N` for rule-line budget, or `--html PATH` for a visual offline report. |
| `sessions` | Rank up to 15 threads by context, peak context, context share, cache reads per tool, friction, errors, disk, or turns. Run `sessions --help` for sort names. |
| `delta` | Compare two saved snapshots or use `--at YYYY-MM-DD --days N`. Use `--metric NAME` to designate a primary metric and `--html PATH` for a visual offline report. |

All three commands accept `--providers claude-code,codex,antigravity` and `--json`. Interactive terminal runs automatically use subtle ANSI colors and divider rules, falling back to plain text when piped or when `NO_COLOR` is set or `TERM=dumb`. Use `--window 24h` and `--until ISO_DATE_OR_TIME` with `doctor` or `sessions`. An `--until` value without an offset uses local time. Use leading flags such as `harness-doctor --window 4d` as shorthand for `doctor`. Use `--version` or `-V` to print the release version.

### Terminal, JSON, and HTML reports

`doctor --json` prints a `harness-doctor.diagnosis/1` object with health, coverage, window bounds, provider summaries, inventory, and up to three findings and threads. Output stays below 8,000 UTF-8 bytes including the newline and uses ASCII escapes for Windows terminals. When the budget trims evidence, `omitted` lists the affected sections or fields. A listed field can still have partial data. Use `--full` for complete detail. Use `--errors --json` to include tool failure categories, normalized block reasons, top tools, top error threads, and inner Codex exits. Expanded output gives these breakdowns and the provider consumption summaries priority over calibration notes, coverage detail, and top threads. Findings give an observed value, threshold, denominator, reversible lever, and verification command. Levers that disable configuration include a safety check.

`doctor` and `sessions` show local project names and transcript paths in interactive text mode when available. The doctor inventory also shows local MCP server and skill names. Piped text and JSON default to strict redaction. Use `--reveal` to show these labels explicitly or `--redact` to hide them in a terminal. `--save`, `--html`, and thresholds files always use strict redaction.

`doctor --html PATH` and `delta --html PATH` render a self-contained light/dark HTML report with inline SVG provider charts, consumption pace cards, findings cards, and drill-down drawers for cold starts, threads, inventory, and (`--errors`) attribution. Detailed finding metrics and secondary drawers start collapsed via pure HTML `<details>` elements. HTML files contain zero `<script>` tags and zero network URLs, write at `0600` without creating persistent salt/state files, apply the same strict redaction, and refuse to overwrite unrelated files, symlinks, or directories.

### Thresholds, calibration, and consumption pace

Built-in thresholds act only as starting reference heuristics (`45,000` median main-thread cold start, `100,000` cache read/tool, `250,000` average context, `8%` harness friction, `5%` agent/env failure rate, `20%` strained threads, `1.5x` quota/baseline pace). Run `doctor --window 7d --calibrate` (with your agent or directly) to record your personal baseline and guardrail budgets in a private `0600` `thresholds.json` file under state directory (or `--thresholds PATH`), without creating a salt file. Calibration caps automatic guardrails at built-in defaults and reports measurements above them. Use an explicit `--set ...:guardrail` to accept a higher value. Adjust any metric per-provider or globally via `--set [provider.]metric=value[:target|guardrail]|off` (`cold_start`, `cache_per_tool`, `avg_context`, `friction`, `agent_env`, `strained`, `hook_latency`, `hook_denials`, `quota_pace`, `burn_ratio`, `daily_non_cache`, `daily_tokens`).

`doctor` uses the same active-day denominator for calibration and current token and activity rates. A UTC date is active when it contains a recorded turn. Partial start and end dates count in proportion to the time inside the window. With a fresh calibration, the same window compares at 1.00×. Profiles saved under older metric definitions trigger a stale-thresholds warning and ignore old calibrated baselines and guardrails (while preserving explicit `:target` / `:guardrail` rules) until you rerun `doctor --window 7d --calibrate`. A relative token alert must exceed the baseline rate times the configured threshold and the peak daily rate, when available. Quota pace requires at least 15% use in the same quota window. Use of at least 80% or a reported limit hit can trigger an alert on its own.

The consumption report shows token volume, reported quota use, and activity relative to the baseline. The `usage-pace` finding flags patterns that can guide a controlled test. The JSON keys `root_cause` and `drivers` retain their existing names and carry observational signals when the data supports them.

`doctor --json --full` prints the schema 0.3 snapshot. When the scan produced suggestions, that print includes them. `doctor --json --save [PATH]` keeps the compact diagnosis on stdout and writes the full snapshot to disk for `delta`. A saved snapshot does not add generated suggestions. A bare `--save` writes under the state directory's `snapshots/` folder. An explicit path can replace an existing snapshot with a valid privacy block. Use a new path for other files, including older snapshots that lack the block.

State defaults to `~/.local/state/harness-doctor`. `HARNESS_DOCTOR_HOME` overrides `$XDG_STATE_HOME/harness-doctor` and the default. A saved salt keeps aliases stable. If no saved salt exists, a plain scan uses an in-memory salt. You can supply `HARNESS_DOCTOR_SALT` or its fallback `HARNESS_TELEMETRY_SALT`. Blank values are unset. Nonblank values must have at least 16 characters after trimming.

### Coverage and accounting

| Provider | Transcript source | Prompt context accounting |
| --- | --- | --- |
| Claude Code | `~/.claude/projects` or `$CLAUDE_CONFIG_DIR/projects` | Uncached input plus cache reads and writes. Chunks for the same message count as one turn per session. |
| Codex | `~/.codex/sessions` or `$CODEX_HOME/sessions` | Input includes cached input. Cache writes count when reported. The adapter reconciles delayed primary and fallback usage with response and turn IDs, usage signatures, and cumulative checkpoints. A matched pair uses the primary timestamp. |
| Antigravity | `transcript.jsonl` under `~/.t3/userdata/providers/antigravity` or `~/.gemini` | Uncached input plus cache reads and writes. The adapter supports Antigravity transcript JSONL. |

Coverage counts matched and scanned files, stale files skipped, unreadable files, parse warnings, and invalid timestamps. The scanner skips files whose modification time is over one hour earlier than the window start. It reads selected files from the first line to preserve earlier events that affect cold starts and pending calls. Preserve modification times with care when restoring transcripts. Exit 0 indicates observed activity, including partial coverage. Exit 3 indicates no observed turns or completed calls. Exit 2 indicates a usage, comparison, or file error.

Tool results count at completion. Pending calls started in the window and had no observed result by its cutoff. The error buckets are harness friction, agent or environment errors, and work or external errors. Each rate uses completed calls as its denominator. Standalone API errors have a separate count. A normal polling timeout from `wait` or `wait_agent` counts as a completed call. Explicit failures still count as errors. The scanner reads up to 12 non-empty lines of a bounded diagnostic to assign fixed block reasons. Codex code-mode `exec` and `wait` results can contain several process receipts. The report counts nonzero receipts and affected wrappers separately from tool failures and friction rates.

Claude Code Stop summaries add recorded hook executions and durations. Matching attachment receipts count once per execution. Blocking errors and decisions to prevent continuation count as denials. The scanner also counts tool-only denials, using tool IDs to match evidence when available and estimating overlap from counts for older records. Because Claude Code logs aggregate Stop/SessionStart/PostToolUse runs while successful PreToolUse checks leave no receipt, `hook_denial_rate` pools recorded runs across events; inspect raw `hook_denials` directly as the PreToolUse signal.

The report counts main-thread and subagent cold starts separately and gives mean, median (p50), and p90 context tokens. Claude Code starts that carry a summary or compaction forward are excluded. Provider breakdowns list the three models and projects with the most measured main-thread starts. `MainCold` shows the count and `ColdP50` shows its median. For a cold-start intervention, run `harness-doctor doctor --window 1h --providers NAME` around the change and compare one fresh main thread before with one after, using each first turn's context. Context share uses declared capacity first. The report labels fallback capacities as defaults or inferred tiers; inferred tiers apply across all undeclared turns for that model in the scan whenever any turn exceeds its family default. Built-in defaults include 1 million tokens for Gemini and Claude Opus 5.5, and 200,000 for Claude Sonnet and Haiku, GPT, o-series, and Codex families. The strained-thread rate counts threads at 65% average or 85% peak context use among threads with usable capacity estimates. Daily rate buckets count each qualifying thread once per UTC day. Disk MB describes the current size of active transcript files.

The inventory covers user rules, hooks, skills, and MCP configuration. For Claude Code it also scans enabled installed plugins (`enabledPlugins` in `settings.json` when present) for plugin skills and MCP configuration, plus MCP configuration for projects seen in the window. The MCP inventory lists configured and observed counts separately. Observed counts cover the distinct server labels the scanner can attribute. Usage remains unknown for shared skills and incomplete data, including Codex MCP calls without a clear server reference.

Claude Code’s cold-start breakdown and inventory show the observed median skill count and listing token estimate from initial skill listings in main-thread transcripts. The listing estimate uses the character count divided by four. Prompt snapshots contribute sample counts, system prompt sizes, and tool-definition counts. The report keeps this evidence beside the static configuration inventory and records numeric metadata only.

Static skill token estimates divide each frontmatter description length by four. The inventory shows the average description cost per skill and omits no-call skill counts for windows under seven days unless measured descriptions exceed 10% of the provider's main cold-start median. Antigravity uses `~/.gemini/config/hooks.json` and `~/.gemini/antigravity/mcp_config.json`, with `~/.gemini/settings.json` as a fallback for missing or empty files.

A seven-day scan can suggest reversible cuts when a configured MCP server has no attributed calls (`unused-mcp`), when 10 or more skills have no attributed calls or observed turn-1 startup loads 50+ skills across `~/.claude/skills`, `~/.claude/commands`, `~/.agents/skills`, or `enabledPlugins` (`unused-skills`), when four or more hook commands are configured (`hook-dispatcher`), when a rules file exceeds its line budget (`rules-index`), or when an active transcript reaches 200 MB (`long-thread`, also noting `modelSettings.<model>.autoCompactWindow` on Claude Code). Shorter windows never treat quiet MCP servers or static skills as unused (though observed turn-1 listings of 50+ skills still surface). Findings for shell blocks and large average context also highlight isolating automated CLI helpers (`--no-session-persistence`, explicit read-only `--tools`, `--strict-mcp-config`, `--setting-sources ""`) and capping auto-compaction. The report does not edit any settings. [Candidate Methods](primitives/README.md)

## Compare windows

Save a baseline with `./scripts/harness-doctor doctor --window 7d --save`. A 24-hour snapshot cannot supply the five full UTC days required of a baseline.

```sh
./scripts/harness-doctor delta --at 2026-11-25 --days 7 --metric friction_rate
```

`--at` sets the split at UTC midnight and defaults to seven days per side. The scan reads eligible files once. The before window is `[at − N days, at)`. The after window is `[at, min(now, at + N days))`. The report sets `partial_after: true` while the after window is open and withholds cache-per-tool comparisons. Other metrics can qualify once they meet the observation and full-day floors.

- **Insufficient data** means either pooled window has fewer than 20 observations, or the baseline has fewer than five qualifying days, or the after window has fewer than three. A qualifying day covers a full UTC day and has at least 20 observations for the metric.
- **Within noise** means the comparison did not meet all movement rules. The pooled value must move at least 10% for tokens or latency, or two percentage points for rates. It must cross the baseline daily band, and a strict majority of qualifying after-days must cross the same edge. The rate floor is a practical threshold. It can mask meaningful changes in rare errors. Read the counts and raw rates when the baseline rate is low.
- **Improved** and **regressed** apply to the designated primary metric. Exploratory rows use **moved** when they meet the same evidence rules. Workload changes can produce the same pattern.
- **Not comparable** covers mismatched provider sets, degraded coverage, saved-window durations that differ by more than 20% of the before duration, differing hook denominators, and measurements missing from either snapshot. Coverage loss applies to the affected provider and to the aggregate. Disk rows are always incomparable because snapshots and scans measure current file sizes.

Rates use summed numerators and denominators. Window percentiles use individual observations. Hook denial rate uses hook runs where available and completed calls otherwise. Current schema 0.3 snapshots use metric definitions version 4. Between versions 3 and 4, delta withholds affected Codex context and cache metrics and Claude Code hook metrics, including affected aggregates. Schema 0.2 snapshots remain readable for compatible metrics.

## License

Licensed under the [MIT License](LICENSE).
