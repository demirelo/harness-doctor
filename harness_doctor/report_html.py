"""Self-contained offline HTML report renderer."""

from __future__ import annotations

from html import escape

from . import __version__
from .delta import METRICS
from .findings import Finding
from .privacy import HTML_REPORT_MARKER
from .suggestions import suggest_cuts
from .thresholds import CONSUMPTION_SIGNALS

RATE_FIELDS = {metric.name for metric in METRICS if metric.kind == "rate"}
PROVIDER_COLORS = {
    "claude-code": "#e08a56",
    "codex": "#58a6ff",
    "antigravity": "#a371f7",
    "overall": "#3fb950",
}

CSS = """
:root {
  color-scheme: dark light;
  --bg: #0d1117;
  --card: #161b22;
  --elev: #1f2630;
  --border: #30363d;
  --text: #e6edf3;
  --muted: #8b949e;
  --accent: #58a6ff;
  --good: #3fb950;
  --good-bg: rgba(63, 185, 80, 0.14);
  --warn: #d29922;
  --warn-bg: rgba(210, 153, 34, 0.14);
  --bad: #f85149;
  --bad-bg: rgba(248, 81, 73, 0.14);
  --info-bg: rgba(88, 166, 255, 0.14);
  --track: #21262d;
  --shadow: 0 1px 3px rgba(0, 0, 0, 0.25);
}
@media (prefers-color-scheme: light) {
  :root {
    --bg: #f6f8fa;
    --card: #ffffff;
    --elev: #f3f5f8;
    --border: #d0d7de;
    --text: #1f2328;
    --muted: #59636e;
    --accent: #0969da;
    --good: #1a7f37;
    --good-bg: rgba(26, 127, 55, 0.10);
    --warn: #9a6700;
    --warn-bg: rgba(154, 103, 0, 0.11);
    --bad: #cf222e;
    --bad-bg: rgba(207, 34, 46, 0.10);
    --info-bg: rgba(9, 105, 218, 0.10);
    --track: #eaeef2;
    --shadow: 0 1px 2px rgba(31, 35, 40, 0.06);
  }
}
* { box-sizing: border-box; }
body {
  margin: 0;
  background: var(--bg);
  color: var(--text);
  font: 14px/1.5 ui-sans-serif, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
  -webkit-font-smoothing: antialiased;
}
.wrap { max-width: 1040px; margin: 0 auto; padding: 24px 18px 40px; }
h1, h2, h3, p { margin: 0; }
.mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-variant-numeric: tabular-nums; }
.num { font-variant-numeric: tabular-nums; text-align: right; white-space: nowrap; }
.muted { color: var(--muted); }
.header {
  display: flex; flex-wrap: wrap; justify-content: space-between; align-items: flex-start; gap: 12px;
  padding: 18px 20px; border-radius: 12px; background: var(--card); border: 1px solid var(--border);
  box-shadow: var(--shadow); margin-bottom: 16px;
}
.brand { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.brand h1 { font-size: 18px; letter-spacing: 0.02em; }
.meta { margin-top: 6px; font-size: 12.5px; color: var(--muted); display: flex; flex-wrap: wrap; gap: 6px 14px; }
.badges { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
.pill {
  display: inline-flex; align-items: center; gap: 5px;
  padding: 2px 9px; border-radius: 999px; font-size: 12px; font-weight: 600;
  border: 1px solid var(--border); background: var(--elev); color: var(--text); white-space: nowrap;
}
.pill-good { color: var(--good); background: var(--good-bg); border-color: transparent; }
.pill-warn { color: var(--warn); background: var(--warn-bg); border-color: transparent; }
.pill-bad { color: var(--bad); background: var(--bad-bg); border-color: transparent; }
.pill-info { color: var(--accent); background: var(--info-bg); border-color: transparent; }
.section { margin-top: 20px; }
.section-head {
  display: flex; justify-content: space-between; align-items: baseline; flex-wrap: wrap; gap: 8px;
  margin-bottom: 10px;
}
.section-head h2 { font-size: 15px; font-weight: 650; letter-spacing: 0.01em; }
.section-head h3 { font-size: 14px; font-weight: 650; }
.section-head span { font-size: 12px; color: var(--muted); }
.grid-kpi { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 12px; }
.grid-2 { display: grid; grid-template-columns: repeat(auto-fit, minmax(310px, 1fr)); gap: 12px; }
.grid-inv { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 12px; }
.card {
  background: var(--card); border: 1px solid var(--border); border-radius: 10px;
  padding: 14px 16px; box-shadow: var(--shadow);
}
.kpi-label { font-size: 12px; color: var(--muted); text-transform: uppercase; letter-spacing: 0.04em; }
.kpi-value { font-size: 22px; font-weight: 700; margin-top: 4px; font-variant-numeric: tabular-nums; }
.kpi-sub { font-size: 12px; color: var(--muted); margin-top: 4px; }
.banner {
  padding: 12px 15px; border-radius: 10px; border: 1px solid var(--border);
  background: var(--warn-bg); margin-bottom: 14px; font-size: 13px;
}
.banner strong { display: block; margin-bottom: 3px; }
.table-wrap { overflow-x: auto; border: 1px solid var(--border); border-radius: 10px; background: var(--card); box-shadow: var(--shadow); }
.table-wrap .pill { font-size: 11px; padding: 1px 7px; }
table { width: 100%; border-collapse: collapse; font-size: 12px; }
th, td { padding: 7px 6px; border-bottom: 1px solid var(--border); text-align: left; }
th { font-size: 10.5px; text-transform: uppercase; letter-spacing: 0.03em; color: var(--muted); background: var(--elev); font-weight: 600; white-space: nowrap; }
.nowrap { white-space: nowrap; }
.subline { font-size: 11.5px; color: var(--muted); margin-top: 2px; }
tr:last-child td { border-bottom: none; }
tr.row-overall td { background: var(--elev); font-weight: 600; }
.dot { display: inline-block; width: 8px; height: 8px; border-radius: 50%; margin-right: 6px; vertical-align: middle; }
.finding { display: flex; flex-direction: column; gap: 10px; margin-bottom: 12px; }
.finding-top { display: flex; justify-content: space-between; align-items: flex-start; gap: 10px; flex-wrap: wrap; }
.finding-title { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; font-size: 15px; font-weight: 650; }
.finding-metric { font-size: 13.5px; font-weight: 600; font-variant-numeric: tabular-nums; }
.kv-row { display: flex; flex-wrap: wrap; gap: 6px; }
.kv { font-size: 12px; padding: 3px 8px; border-radius: 6px; background: var(--elev); border: 1px solid var(--border); }
.action-box { background: var(--elev); border-left: 3px solid var(--accent); padding: 9px 12px; border-radius: 6px; font-size: 13px; }
.action-box code, .verify-box code {
  background: var(--bg); padding: 1px 5px; border-radius: 4px; border: 1px solid var(--border);
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 12px;
}
.verify-box { font-size: 12.5px; color: var(--muted); display: flex; flex-wrap: wrap; gap: 6px 12px; align-items: center; }
.bar-row { display: flex; align-items: center; gap: 10px; margin: 7px 0; font-size: 12.5px; }
.bar-label { width: 156px; flex-shrink: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.bar-track { flex: 1; height: 8px; background: var(--track); border-radius: 999px; overflow: hidden; }
.bar-fill { height: 100%; border-radius: 999px; background: var(--accent); }
.bar-val { width: 58px; text-align: right; color: var(--muted); font-variant-numeric: tabular-nums; flex-shrink: 0; }
.inv-line { display: flex; justify-content: space-between; gap: 10px; padding: 5px 0; border-bottom: 1px dashed var(--border); font-size: 12.5px; }
.inv-line:last-child { border-bottom: none; }
.chart-svg { width: 100%; height: auto; display: block; }
.details-inline { border-top: 1px dashed var(--border); padding-top: 8px; }
.details-inline summary, .section-details > summary { cursor: pointer; list-style: none; user-select: none; }
.details-inline summary::-webkit-details-marker, .section-details > summary::-webkit-details-marker { display: none; }
.details-inline summary { display: flex; justify-content: space-between; align-items: center; gap: 8px; font-size: 12.5px; color: var(--muted); }
.details-inline summary:hover { color: var(--text); }
.summary-toggle { display: inline-flex; align-items: center; gap: 6px; font-weight: 600; }
.summary-toggle::before, .section-details > summary h2::before {
  content: "\\25B8"; display: inline-block; font-size: 11px; color: var(--muted);
}
details[open] > summary .summary-toggle::before, .section-details[open] > summary h2::before { content: "\\25BE"; }
.details-inline .details-body { margin-top: 10px; display: flex; flex-direction: column; gap: 10px; }
.section-details {
  margin-top: 14px; background: var(--card); border: 1px solid var(--border);
  border-radius: 10px; box-shadow: var(--shadow);
}
.section-details > summary {
  padding: 12px 16px; display: flex; justify-content: space-between; align-items: baseline; flex-wrap: wrap; gap: 8px;
}
.section-details > summary:hover { background: var(--elev); border-radius: 10px; }
.section-details[open] > summary { border-bottom: 1px solid var(--border); border-radius: 10px 10px 0 0; }
.section-details > summary h2 { font-size: 14.5px; font-weight: 650; letter-spacing: 0.01em; display: inline-flex; align-items: center; gap: 8px; }
.section-details > summary > span { font-size: 12px; color: var(--muted); }
.section-details > .section-body { padding: 14px 16px; }
.section-details .table-wrap { box-shadow: none; }
footer { margin-top: 26px; padding-top: 12px; border-top: 1px solid var(--border); font-size: 12px; color: var(--muted); display: flex; justify-content: space-between; flex-wrap: wrap; gap: 8px; }
"""


def _esc(value: object) -> str:
    return escape(str(value), quote=True)


def _collapsible_section(title: str, subtitle: str, body_html: str) -> str:
    sub = f"<span>{_esc(subtitle)}</span>" if subtitle else ""
    return (
        f'<details class="section-details">'
        f'<summary><h2>{_esc(title)}</h2>{sub}</summary>'
        f'<div class="section-body">{body_html}</div></details>'
    )


def _default_format(value, metric: str = "") -> str:
    if value is None:
        return "n/a"
    if metric in RATE_FIELDS:
        return f"{value:.2%}"
    if metric.endswith(("_tokens", "_per_tool", "_per_day")):
        return f"{round(value):,}"
    if isinstance(value, float):
        return f"{value:,.0f}" if value.is_integer() else f"{value:,.2f}"
    return f"{value:,}"


def _finding_format(value, unit: str, fmt) -> str:
    if unit == "rate":
        return fmt(value, "friction_rate")
    if unit in ("tokens", "tokens/tool", "tokens/day"):
        return fmt(value, "_tokens")
    return fmt(value)


def _pill_class(status: str) -> str:
    if status in ("observed", "healthy", "improved", "pass", "normal"):
        return "pill-good"
    if status in ("partial_coverage", "medium", "not_comparable", "attention", "partial", "fast", "mixed"):
        return "pill-warn"
    if status in ("high", "regressed", "no_data", "parse_failure", "no_sources", "empty_window",
                  "budget_exceeded", "harness_related"):
        return "pill-bad"
    if status in ("moved", "workload_driven"):
        return "pill-info"
    return ""


def _provider_dot(provider: str) -> str:
    color = PROVIDER_COLORS.get(provider, "#8b949e")
    return f'<span class="dot" style="background:{color}"></span>'


def _html_shell(title: str, body: str) -> str:
    return (
        f"<!DOCTYPE html>\n"
        f"{HTML_REPORT_MARKER}\n"
        f'<html lang="en">\n'
        f"<head>\n"
        f'<meta charset="utf-8">\n'
        f'<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>{_esc(title)}</title>\n"
        f"<style>{CSS}</style>\n"
        f"</head>\n"
        f"<body>\n"
        f'<main class="wrap">\n{body}\n'
        f"<footer><span>Harness Doctor v{_esc(__version__)} · Offline report</span>"
        f"<span>Strict privacy · Zero network · Local logs only</span></footer>\n"
        f"</main>\n"
        f"</body>\n</html>\n"
    )


def _svg_bar_panel(title: str, subtitle: str, items: list[tuple[str, float | None, str, str]]) -> str:
    numeric = [value for _, value, _, _ in items if isinstance(value, (int, float)) and value >= 0]
    if not numeric or max(numeric) <= 0:
        return (
            f'<div class="card"><div class="section-head"><h3>{_esc(title)}</h3>'
            f'<span>{_esc(subtitle)}</span></div>'
            f'<p class="muted" style="padding:18px 0">No usable numeric observations in this window.</p></div>'
        )
    peak = max(numeric)
    row_h = 30
    top_pad = 10
    height = top_pad + len(items) * row_h + 6
    label_x = 0
    bar_x = 102
    bar_w = 212
    val_x = 398
    svg_rows = []
    for index, (label, value, text, color) in enumerate(items):
        y = top_pad + index * row_h
        width = 0.0 if not isinstance(value, (int, float)) or value <= 0 else max(3.0, (value / peak) * bar_w)
        svg_rows.append(
            f'<text x="{label_x}" y="{y + 14}" fill="currentColor" font-size="12" font-weight="600">{_esc(label)}</text>'
            f'<rect x="{bar_x}" y="{y + 4}" width="{bar_w}" height="12" rx="6" fill="var(--track)"/>'
            f'<rect x="{bar_x}" y="{y + 4}" width="{width:.1f}" height="12" rx="6" fill="{color}"/>'
            f'<text x="{val_x}" y="{y + 14}" fill="var(--muted)" font-size="12" text-anchor="end" '
            f'class="mono">{_esc(text)}</text>'
        )
    return (
        f'<div class="card">'
        f'<div class="section-head"><h3>{_esc(title)}</h3><span>{_esc(subtitle)}</span></div>'
        f'<svg class="chart-svg" viewBox="0 0 400 {height}" role="img" aria-label="{_esc(title)}">'
        f'{"".join(svg_rows)}</svg></div>'
    )


def _inventory_text(item: dict, fmt) -> str:
    count = fmt(item["count"]) if item.get("status") == "known" else "unknown"
    details = []
    if "description_tokens_estimate" in item:
        details.append(f"~{fmt(item['description_tokens_estimate'])} description tokens")
        if item.get("avg_description_tokens_estimate") is not None:
            details.append(f"~{fmt(item['avg_description_tokens_estimate'])} tokens/skill")
    if (usage := item.get("usage")) and usage["status"] != "short_window":
        details.append("usage unknown" if usage["status"] == "unknown" else f"{fmt(usage['count'])} with no calls observed")
    return f"{count} ({', '.join(details)})" if details else count


def _render_findings(findings: list[Finding], fmt, health: str = "healthy") -> str:
    if not findings:
        if health == "no_data":
            pill, label, text = "pill-bad", "NO_DATA", "No usable data in this window. Follow the recovery step."
        elif health != "healthy":
            pill, label, text = ("pill-warn", "PARTIAL COVERAGE",
                                 "No findings crossed thresholds, but coverage is incomplete. Check coverage gaps.")
        else:
            pill, label, text = "pill-good", "HEALTHY", "No findings crossed diagnostic thresholds in this window."
        return (
            '<section class="section"><div class="section-head"><h2>Top findings</h2>'
            '<span>Diagnostic thresholds</span></div>'
            f'<div class="card"><span class="pill {pill}">{label}</span> '
            f'<span>{_esc(text)}</span></div></section>'
        )
    cards = []
    for finding in findings:
        sev_label = {"high": "HIGH", "medium": "MED", "low": "LOW"}[finding.severity]
        obs_str = _finding_format(finding.observed, finding.unit, fmt)
        thr_str = _finding_format(finding.threshold, finding.unit, fmt)
        unit = "" if finding.unit == "rate" else f" {finding.unit}"
        obs_word = "observation" if finding.denominator == 1 else "observations"
        chips = []
        for culprit in finding.culprits:
            for key, value in culprit.items():
                label = "signal" if key == "root_cause" else key.replace("_", " ")
                if key == "root_cause":
                    value = CONSUMPTION_SIGNALS.get(value)
                if value is None or isinstance(value, (int, float)):
                    rendered = fmt(value) + ("%" if value is not None and "_pct" in key else "")
                else:
                    rendered = str(value)
                chips.append(f'<span class="kv"><strong>{_esc(label)}:</strong> {_esc(rendered)}</span>')
        levers_html = "".join(
            f'<div class="action-box"><strong>Next step:</strong> {_esc(lever.action)} · '
            f'<code>{_esc(lever.target_config_logical_path)}</code>'
            f'<div class="muted" style="margin-top:3px">{_esc(" ".join(lever.steps))}</div></div>'
            for lever in finding.levers
        )
        safety_html = (
            f'<div class="muted" style="font-size:12.5px"><strong>Safety:</strong> {_esc(finding.deletion_safety_check)}</div>'
            if finding.deletion_safety_check else ""
        )
        src_badge = (
            f'<span class="pill pill-info">{_esc(finding.threshold_intent)}</span>'
            if finding.threshold_source != "default" else ""
        )
        earliest = finding.verify.earliest_date
        timing = f'<span>Earliest UTC date <span class="mono">{_esc(earliest)}</span></span>' if earliest else ""
        n_chips = len(chips)
        detail_label = "Measured details &amp; verification" if n_chips else "Verify &amp; notes"
        detail_badge = f'<span class="mono">{n_chips} {"detail" if n_chips == 1 else "details"}</span>' if n_chips else ""
        details_body = (
            (f'<div class="kv-row">{"".join(chips)}</div>' if chips else "")
            + f'<div class="muted" style="font-size:12.5px">{_esc(finding.evidence_note)}</div>'
            + safety_html
            + f'<div class="verify-box"><span><strong>Verify:</strong> <code>{_esc(finding.verify.command)}</code></span>'
            f'{timing}</div>'
        )
        details_html = (
            f'<details class="details-inline">'
            f'<summary><span class="summary-toggle">{detail_label}</span>{detail_badge}</summary>'
            f'<div class="details-body">{details_body}</div></details>'
        )
        cards.append(
            f'<div class="card finding">'
            f'<div class="finding-top">'
            f'<div class="finding-title"><span class="pill {_pill_class(finding.severity)}">{sev_label}</span>'
            f'<span>{_esc(finding.title)}</span>'
            f'<span class="pill">{_provider_dot(finding.provider)}{_esc(finding.provider)}</span>{src_badge}</div>'
            f'<div class="finding-metric">{_esc(obs_str)} <span class="muted">vs {_esc(thr_str)}{_esc(unit)}</span>'
            f' <span class="pill">{finding.denominator:,} {obs_word}</span></div>'
            f'</div>'
            + levers_html
            + details_html
            + "</div>"
        )
    return (
        f'<section class="section"><div class="section-head"><h2>Top findings</h2>'
        f'<span>Ranked by impact across observed providers</span></div>{"".join(cards)}</section>'
    )


def _render_suggestions(report: dict) -> str:
    items = suggest_cuts(report)
    if not items:
        return ""
    cards = []
    for item in items:
        cards.append(
            f'<div class="card"><div class="finding-title">'
            f'<span class="pill pill-info">{_esc(item["id"])}</span>'
            f'<span>{_esc(item["provider"])}</span></div>'
            f'<p style="margin-top:8px">{_esc(item["evidence"])}</p>'
            f'<div class="action-box"><strong>Next step:</strong> {_esc(item["action"])}'
            f' · <code>{_esc(item["path"])}</code></div>'
            f'<p class="muted">Metric: <span class="mono">{_esc(item["metric"])}</span></p>'
            f'<p class="muted">{_esc(item["safety"])}</p></div>'
        )
    return (
        '<section class="section"><div class="section-head"><h2>Suggested cuts</h2>'
        '<span>One reversible change, then measure</span></div>'
        + "".join(cards) + "</section>"
    )


def _render_threads(threads: list[dict], fmt) -> str:
    if not threads:
        return ""
    rows = []
    for row in threads:
        field = "friction_rate" if row["metric_name"] == "max_context_share" else ""
        val = fmt(row["metric_value"], field)
        cat = f'<div class="subline"><span class="pill">{_esc(row["top_category"])}</span></div>' if row["top_category"] else ""
        rows.append(
            f"<tr>"
            f'<td><div class="nowrap">{_provider_dot(row["provider"])}<strong>{_esc(row["provider"])}</strong> '
            f'<span class="mono">{_esc(row["session_hash"])}</span></div>'
            f'<div class="subline mono">{_esc(row["kind"])} · {_esc(row["utc_date"] or "n/a")}</div></td>'
            f'<td class="mono nowrap">{_esc(row["model"])}</td>'
            f'<td class="num mono">{row["turns"]:,}</td>'
            f'<td class="num mono">{row["size_mb"]:,.2f} MB</td>'
            f'<td class="mono">{_esc(row["metric_name"])}: <strong>{_esc(val)}</strong>{cat}</td>'
            f"</tr>"
        )
    return _collapsible_section(
        "Top threads",
        f"{len(threads)} highlighted {'thread' if len(threads) == 1 else 'threads'} · highest context strain, disk footprint, or error density",
        '<div class="table-wrap"><table>'
        "<thead><tr><th>Thread</th><th>Model</th>"
        '<th class="num">Turns</th><th class="num">Disk</th><th>Trigger</th></tr></thead>'
        f'<tbody>{"".join(rows)}</tbody></table></div>',
    )


def _render_inventory(inventory: dict, fmt) -> str:
    shared_text = _inventory_text(inventory["shared_skills"], fmt)
    cards = []
    for provider, inv in inventory["by_provider"].items():
        rules = inv["rules"]
        rules_val = (
            f'{_inventory_text(rules, fmt)} · {fmt(rules["lines"])} lines '
            f'(~{fmt(rules["tokens_estimate"])} tok, {fmt(rules["lines_over_budget"])} over)'
        )
        plugin_skills = ""
        if "plugin_skills" in inv:
            plugin_skills = (f'<div class="inv-line"><span class="muted">Plugin skills</span>'
                             f'<span class="mono">{_esc(_inventory_text(inv["plugin_skills"], fmt))}</span></div>')
        observed = ""
        if startup := inv.get("observed_startup"):
            if startup["initial_skill_samples"]:
                skill_counts = (f"Median {fmt(startup['p50_initial_skill_count'])} skills, "
                                f"~{fmt(startup['p50_initial_skill_tokens_estimate'])} tokens")
                observed += (f'<div class="inv-line"><span class="muted">Initial skill listings ({startup["initial_skill_samples"]:,})</span>'
                             f'<span class="mono">{_esc(skill_counts)}</span></div>')
            if startup["prompt_snapshots"]:
                prompt_size = f"Median {fmt(startup['p50_system_prompt_chars'])} system prompt characters"
                observed += (f'<div class="inv-line"><span class="muted">Prompt snapshots ({startup["prompt_snapshots"]:,})</span>'
                             f'<span class="mono">{_esc(prompt_size)}</span></div>')
        cards.append(
            f'<div class="card">'
            f'<div style="font-weight:650;margin-bottom:8px">{_provider_dot(provider)}{_esc(provider)}</div>'
            f'<div class="inv-line"><span class="muted">Rules</span><span class="mono">{_esc(rules_val)}</span></div>'
            f'<div class="inv-line"><span class="muted">MCP configured</span><span class="mono">{_esc(_inventory_text(inv["mcp"], fmt))}</span></div>'
            f'<div class="inv-line"><span class="muted">MCP observed</span><span class="mono">{_esc(_inventory_text(inv["mcp"]["observed_in_window"], fmt))}</span></div>'
            f'<div class="inv-line"><span class="muted">User skills</span><span class="mono">{_esc(_inventory_text(inv["skills"], fmt))}</span></div>'
            f'{plugin_skills}{observed}'
            f'<div class="inv-line"><span class="muted">Hooks</span><span class="mono">{_esc(_inventory_text(inv["hooks"], fmt))}</span></div>'
            f'</div>'
        )
    return _collapsible_section(
        "Cold-start inventory",
        f'{inventory["scope"]} · Shared skills: {shared_text}',
        f'<div class="grid-inv">{"".join(cards)}</div>',
    )


def _render_cold_starts(breakdown: dict, fmt) -> str:
    rows = []
    for provider, groups in breakdown.items():
        for kind in ("model", "project"):
            for row in groups[f"by_{kind}"]:
                rows.append(
                    f'<tr><td>{_provider_dot(provider)}{_esc(provider)}</td><td>{kind}</td>'
                    f'<td class="mono">{_esc(row[kind])}</td><td class="num mono">{row["count"]:,}</td>'
                    f'<td class="num mono">{_esc(fmt(row["p50_context_tokens"], "p50_context_tokens"))}</td>'
                    f'<td class="num mono">{_esc(fmt(row["avg_context_tokens"], "avg_context_tokens"))}</td></tr>'
                )
    if not rows:
        return ""
    return _collapsible_section(
        "Main-thread cold starts",
        f"{len(rows)} model & project {'row' if len(rows) == 1 else 'rows'}",
        '<div class="table-wrap"><table><thead><tr><th>Provider</th><th>Group</th><th>Model or project</th>'
        '<th class="num">Count</th><th class="num">Median tokens</th><th class="num">Mean tokens</th></tr></thead>'
        f'<tbody>{"".join(rows)}</tbody></table></div>',
    )


def _render_error_bars(title: str, mapping: dict[str, int], color: str) -> str:
    if not mapping:
        return (
            f'<div class="card"><div class="section-head"><h3>{_esc(title)}</h3></div>'
            f'<p class="muted">None observed.</p></div>'
        )
    items = list(mapping.items())[:8]
    peak = max(items, key=lambda pair: pair[1])[1] or 1
    bars = "".join(
        f'<div class="bar-row">'
        f'<span class="bar-label mono" title="{_esc(name)}">{_esc(name)}</span>'
        f'<div class="bar-track"><div class="bar-fill" style="width:{max(3, round(100 * count / peak))}%;background:{color}"></div></div>'
        f'<span class="bar-val mono">{count:,}</span></div>'
        for name, count in items
    )
    return f'<div class="card"><div class="section-head"><h3>{_esc(title)}</h3></div>{bars}</div>'


def _render_errors(report: dict, fmt) -> str:
    overall = report["overall"]
    attribution = report["error_attribution"]
    sessions = attribution["top_error_sessions"][:8]
    session_table = ""
    if sessions:
        rows = "".join(
            f"<tr><td>{_provider_dot(s['provider'])}{_esc(s['provider'])}</td>"
            f'<td class="mono">{_esc(s["session_hash"])}</td>'
            f'<td class="num mono">{s["tool_errors"]:,}</td>'
            f'<td class="num mono">{s["hook_denials"]:,}</td>'
            f'<td class="num mono">{s["api_errors"]:,}</td></tr>'
            for s in sessions
        )
        session_table = (
            '<div class="table-wrap" style="margin-top:12px"><table>'
            '<thead><tr><th>Provider</th><th>Thread</th><th class="num">Tool errors</th>'
            '<th class="num">Hook denials</th><th class="num">API errors</th></tr></thead>'
            f"<tbody>{rows}</tbody></table></div>"
        )
    summary = (
        f'Tool error rate {fmt(overall["tool_error_rate"], "tool_error_rate")} · '
        f'{overall["friction_errors"]:,} harness · {overall["agent_or_env_errors"]:,} agent/env · '
        f'{overall["work_external_errors"]:,} work/external · {overall["api_errors"]:,} standalone API · '
        f'{overall["hook_denials"]:,} hook denials'
    )
    details = ""
    if codex := report["by_provider"].get("codex"):
        codex_details = (f"Codex tool failures {codex['tool_errors']:,} · Inner nonzero process exits "
                         f"{attribution['inner_nonzero_process_exits']:,} · "
                         f"Affected wrappers {attribution['wrappers_with_nonzero_process_exits']:,}")
        details += f'<p class="muted" style="font-size:12px;margin:0 0 8px">{_esc(codex_details)}</p>'
    if (claude := report["by_provider"].get("claude-code")) and claude["hook_runs"]:
        hook_details = (f"Claude Code hook denials {claude['hook_denials']:,} / {claude['hook_denial_observations']:,}"
                        f" ({fmt(claude['hook_denial_rate'], 'hook_denial_rate')})"
                        f" · {claude['stop_hook_runs']:,} Stop hook runs"
                        + (f" ({claude['stop_hook_denials']:,} blocks)" if "stop_hook_denials" in claude else ""))
        details += f'<p class="muted" style="font-size:12px;margin:0 0 8px">{_esc(hook_details)}</p>'
    exits = attribution["inner_nonzero_by_wrapper"]
    receipt_bars = _render_error_bars("Inner nonzero exits by wrapper", exits, "var(--accent)") if exits else ""
    return _collapsible_section(
        "Error & friction attribution",
        summary,
        f'{details}<div class="grid-2">'
        f'{_render_error_bars("Tool errors by category", attribution["by_category"], "var(--warn)")}'
        f'{_render_error_bars("Friction by category", attribution["friction_by_category"], "var(--bad)")}'
        f'{_render_error_bars("Top block reasons", attribution["top_block_reasons"], "var(--bad)")}'
        f'{_render_error_bars("Tool errors by tool", attribution["by_tool"], "var(--accent)")}'
        f'{receipt_bars}</div>{session_table}',
    )


def _render_consumption(report: dict, consumption: dict | None, fmt) -> str:
    if not consumption:
        return ""
    cards = []
    for provider, crow in consumption["by_provider"].items():
        if not (report["by_provider"].get(provider, {}).get("turns") or crow.get("quota")):
            continue
        status = crow.get("status", "normal")
        lines = [
            f'<div class="inv-line"><span class="muted">Non-cache tokens / active day</span>'
            f'<span class="mono">{_esc(fmt(crow.get("non_cache_tokens_per_day"), "_per_day"))}</span></div>',
            f'<div class="inv-line"><span class="muted">Total tokens / active day</span>'
            f'<span class="mono">{_esc(fmt(crow.get("tokens_per_day"), "_per_day"))}</span></div>',
        ]
        for key, label in (("non_cache_vs_baseline", "Non-cache token ratio"), ("total_vs_baseline", "Total token ratio"),
                           ("volume_vs_baseline", "Activity ratio")):
            if crow.get(key) is not None:
                lines.append(
                    f'<div class="inv-line"><span class="muted">{label} vs baseline</span>'
                    f'<span class="mono">{crow[key]:.2f}x</span></div>'
                )
        quota_html = ""
        if quota := crow.get("quota"):
            bars = []
            for slot_name, slot in quota["slots"].items():
                used = slot["used_percent"]
                fill_color = "var(--bad)" if used >= 85 else "var(--warn)" if used >= 65 else "var(--good)"
                meta = f"{slot['window_hours']:g}h quota"
                if slot.get("pace_ratio") is not None:
                    meta += f" · {slot['pace_ratio']:.2f}x pace"
                if slot.get("resets_at_utc"):
                    meta += f" · resets {slot['resets_at_utc'][:16].replace('T', ' ')}Z"
                bars.append(
                    f'<div style="margin-top:8px">'
                    f'<div style="display:flex;justify-content:space-between;font-size:12px">'
                    f'<span class="muted">{_esc(slot_name)} ({_esc(slot["plan_type"] or "plan")})</span>'
                    f'<span class="mono"><strong>{used:.1f}%</strong></span></div>'
                    f'<div class="bar-track" style="margin:4px 0"><div class="bar-fill" '
                    f'style="width:{min(100, max(2, round(used)))}%;background:{fill_color}"></div></div>'
                    f'<div class="subline mono">{_esc(meta)}</div></div>'
                )
            quota_html = "".join(bars)
        signal_html = ""
        if signal := CONSUMPTION_SIGNALS.get(crow.get("root_cause")):
            drivers = ", ".join(crow.get("drivers") or ()).replace("_", " ")
            signal_html = (f'<p class="muted" style="font-size:12px;margin-top:8px">{_esc(signal.capitalize())}'
                           f'{_esc(" · " + drivers) if drivers else ""}</p>')
        cards.append(
            f'<div class="card">'
            f'<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px">'
            f'<span style="font-weight:650">{_provider_dot(provider)}{_esc(provider)}</span>'
            f'<span class="pill {_pill_class(status)}">{_esc(status)}</span></div>'
            f'{"".join(lines)}{quota_html}{signal_html}</div>'
        )
    if not cards:
        return ""
    subtitle = (
        "Stale thresholds profile · rerun --window 7d --calibrate (calibrated baseline/guardrails ignored)"
        if consumption.get("stale_profile")
        else "Compared against saved baseline" if consumption.get("calibrated")
        else "Uncalibrated · run --window 7d --calibrate to set baseline"
    )
    return (
        f'<section class="section"><div class="section-head"><h2>Subscription &amp; consumption</h2>'
        f'<span>{_esc(subtitle)}</span></div><div class="grid-inv">{"".join(cards)}</div></section>'
    )


def render_doctor_html(
    report: dict,
    findings: list[Finding],
    threads: list[dict],
    *,
    expanded: bool = False,
    format_value=None,
    consumption: dict | None = None,
) -> str:
    """Render a self-contained offline HTML doctor report."""
    fmt = format_value or _default_format
    status = report["coverage_status"]
    health = "no_data" if report.get("recovery") else "attention" if findings or status != "observed" else "healthy"
    stale = sum(row["files_skipped_stale"] for row in report["coverage"].values())
    observed_count = sum(row["status"] in ("observed", "partial_coverage") for row in report["coverage"].values())
    overall = report["overall"]
    window = report["window"]

    coverage_html = ""
    if status != "observed":
        cov_rows = "".join(
            f'<tr><td>{_esc("antigravity (transcript.jsonl)" if name == "antigravity" else name)}</td>'
            f'<td><span class="pill {_pill_class(stats["status"])}">{_esc(stats["status"])}</span></td>'
            f'<td class="num mono">{stats["files_scanned"]}/{stats["files_matched"]}</td>'
            f'<td class="num mono">{stats["files_skipped_stale"]:,}</td>'
            f'<td class="num mono">{stats["unreadable_files"]:,}</td>'
            f'<td class="num mono">{stats["parse_warnings"]:,}</td>'
            f'<td class="mono">{_esc(", ".join(stats["roots_logical"]))}</td></tr>'
            for name, stats in report["coverage"].items()
        )
        recovery_note = f"<p>{_esc(report['recovery'])}</p>" if report.get("recovery") else ""
        coverage_html = (
            f'<div class="banner"><strong>Coverage: {_esc(status)}</strong>{recovery_note}</div>'
            '<div class="table-wrap" style="margin-bottom:14px"><table>'
            '<thead><tr><th>Provider</th><th>Status</th><th class="num">Scanned</th><th class="num">Stale</th>'
            '<th class="num">Unreadable</th><th class="num">Warnings</th><th>Logical roots</th></tr></thead>'
            f"<tbody>{cov_rows}</tbody></table></div>"
        )

    header = (
        f'<header class="header">'
        f'<div><div class="brand"><h1>HARNESS DOCTOR <span class="mono muted">v{_esc(__version__)}</span></h1>'
        f'<span class="pill {_pill_class(health)}">{_esc(health.upper())}</span>'
        f'<span class="pill {_pill_class(status)}">Coverage: {_esc(status)}</span></div>'
        f'<div class="meta">'
        f'<span>Window: <strong>{_esc(window["label"])}</strong> '
        f'<span class="mono">[{_esc(window["since_utc"])}, {_esc(window["until_utc"])})</span></span>'
        f'<span>{overall["sessions"]:,} {"thread" if overall["sessions"] == 1 else "threads"} · '
        f'{observed_count} {"provider" if observed_count == 1 else "providers"} · {stale:,} stale skipped</span>'
        f'</div></div>'
        f'<div class="badges"><span class="pill pill-info">Offline</span><span class="pill">Zero script</span>'
        f'<span class="pill">Redacted</span></div>'
        f"</header>"
    )

    kpis = (
        '<section class="grid-kpi">'
        f'<div class="card"><div class="kpi-label">Completed calls</div>'
        f'<div class="kpi-value">{overall["completed_tool_calls"]:,}</div>'
        f'<div class="kpi-sub">across {overall["sessions"]:,} threads · {overall["turns"]:,} turns</div></div>'
        f'<div class="card"><div class="kpi-label">Harness friction</div>'
        f'<div class="kpi-value">{_esc(fmt(overall["friction_rate"], "friction_rate"))}</div>'
        f'<div class="kpi-sub">{overall["friction_errors"]:,} friction · '
        f'{_esc(fmt(overall["agent_or_env_rate"], "agent_or_env_rate"))} agent/env</div></div>'
        f'<div class="card"><div class="kpi-label">Avg context</div>'
        f'<div class="kpi-value">{_esc(fmt(overall["avg_context_tokens"], "avg_context_tokens"))}</div>'
        f'<div class="kpi-sub">{overall["main_cold_start_count"]:,} main cold starts</div></div>'
        f'<div class="card"><div class="kpi-label">Cache read / tool</div>'
        f'<div class="kpi-value">{_esc(fmt(overall["cache_read_per_tool"], "cache_read_per_tool"))}</div>'
        f'<div class="kpi-sub">tool error rate {_esc(fmt(overall["tool_error_rate"], "tool_error_rate"))}</div></div>'
        "</section>"
    )

    ctx_items = [
        (name, row.get("avg_context_tokens"), fmt(row.get("avg_context_tokens"), "avg_context_tokens"),
         PROVIDER_COLORS.get(name, "var(--accent)"))
        for name, row in report["by_provider"].items()
    ]
    cache_items = [
        (name, row.get("cache_read_per_tool"), fmt(row.get("cache_read_per_tool"), "cache_read_per_tool"),
         PROVIDER_COLORS.get(name, "var(--accent)"))
        for name, row in report["by_provider"].items()
    ]
    charts = (
        f'<section class="section"><div class="section-head"><h2>Provider footprint</h2>'
        f'<span>Tokens per turn and cache-read efficiency</span></div>'
        f'<div class="grid-2">'
        f'{_svg_bar_panel("Avg context tokens", "mean prompt size", ctx_items)}'
        f'{_svg_bar_panel("Cache read / tool", "per completed call", cache_items)}'
        f"</div></section>"
    )

    provider_rows = []
    for name, row in (*report["by_provider"].items(), ("Overall", overall)):
        cls = ' class="row-overall"' if name == "Overall" else ""
        dot = "" if name == "Overall" else _provider_dot(name)
        provider_rows.append(
            f'<tr{cls}><td class="nowrap">{dot}{_esc(name)}</td>'
            f'<td class="num mono">{row["sessions"]:,}</td>'
            f'<td class="num mono">{row["completed_tool_calls"]:,}</td>'
            f'<td class="num mono">{_esc(fmt(row["friction_rate"], "friction_rate"))}</td>'
            f'<td class="num mono">{_esc(fmt(row["agent_or_env_rate"], "agent_or_env_rate"))}</td>'
            f'<td class="num mono">{_esc(fmt(row["avg_context_tokens"], "avg_context_tokens"))}</td>'
            f'<td class="num mono">{row["main_cold_start_count"]:,}</td>'
            f'<td class="num mono">{_esc(fmt(row["main_cold_start_p50_context_tokens"], "main_cold_start_p50_context_tokens"))}</td>'
            f'<td class="num mono">{_esc(fmt(row["cache_read_per_tool"], "cache_read_per_tool"))}</td></tr>'
        )
    table = (
        '<section class="section"><div class="section-head"><h2>Provider breakdown</h2>'
        '<span>Local telemetry across enabled harnesses</span></div>'
        '<div class="table-wrap"><table><thead><tr><th>Provider</th><th class="num">Threads</th>'
        '<th class="num">Completed</th><th class="num">Friction</th><th class="num">Agent/Env</th>'
        '<th class="num">Avg Ctx</th><th class="num">MainCold</th><th class="num">ColdP50</th>'
        '<th class="num">Cache/Tool</th></tr></thead>'
        f'<tbody>{"".join(provider_rows)}</tbody></table></div></section>'
    )

    sections = [
        header,
        coverage_html,
        kpis,
        charts,
        table,
        _render_consumption(report, consumption or report.get("consumption_analysis"), fmt),
        _render_findings(findings, fmt, health),
        _render_suggestions(report),
        _render_cold_starts(report["cold_start_breakdown"], fmt),
        _render_threads(threads, fmt),
        _render_inventory(report["cold_start_inventory"], fmt),
    ]
    if expanded:
        sections.append(_render_errors(report, fmt))
    return _html_shell(f"Harness Doctor {__version__} · {window['label']}", "\n".join(part for part in sections if part))


def render_delta_html(report: dict, *, format_value=None) -> str:
    """Render a self-contained offline HTML delta comparison report."""
    fmt = format_value or _default_format
    summary = report["summary"]
    primary = report.get("primary_metric")
    side_cards = []
    for side in ("before", "after"):
        window = report[f"{side}_window"]
        status = report[f"{side}_coverage_status"] or "unknown"
        counts = report[f"{side}_coverage"]
        stale = sum(row["files_skipped_stale"] for row in counts.values() if "files_skipped_stale" in row)
        stale_txt = f" · {stale:,} stale skipped" if stale else ""
        recovery = report["recovery"].get(side, "")
        rec_html = f'<div class="muted" style="margin-top:4px">{_esc(recovery)}</div>' if recovery else ""
        side_cards.append(
            f'<div class="card"><div class="section-head"><h3>{_esc(side.capitalize())} window</h3>'
            f'<span class="pill {_pill_class(status)}">{_esc(status)}</span></div>'
            f'<div class="mono" style="font-size:12.5px">[{_esc(window["since_utc"])}, {_esc(window["until_utc"])})</div>'
            f'<div class="muted" style="font-size:12.5px;margin-top:4px">{window["duration_hours"]:.2f} h{_esc(stale_txt)}</div>'
            f"{rec_html}</div>"
        )

    warnings = []
    if report.get("at_mode"):
        days = max(1, round(report["before_window"]["duration_hours"] / 24))
        warnings.append(f"Exploratory shifts across {days}-day windows can reflect normal changes in workload with the same configuration.")
    if report.get("partial_after"):
        warnings.append("The after window is still open. Duration-sensitive metrics are marked accordingly.")
    if "partial_coverage" in (report.get("before_coverage_status"), report.get("after_coverage_status")):
        warnings.append("Coverage is partial on at least one side. Check provider coverage statuses.")
    banner = (
        f'<div class="banner"><strong>Comparison caveats</strong>{" ".join(_esc(w) for w in warnings)}</div>'
        if warnings else ""
    )

    badges = (
        f'<section class="section" style="display:flex;flex-wrap:wrap;gap:8px">'
        f'<span class="pill pill-good">improved: {summary["improved_count"]}</span>'
        f'<span class="pill pill-bad">regressed: {summary["regressed_count"]}</span>'
        f'<span class="pill pill-info">moved: {summary["moved_count"]}</span>'
        f'<span class="pill">within_noise: {summary["within_noise_count"]}</span>'
        f'<span class="pill">insufficient_data: {summary["insufficient_data_count"]}</span>'
        f'<span class="pill pill-warn">not_comparable: {summary["not_comparable_count"]}</span>'
        f"</section>"
    )

    tables = []
    for title, rows in (("Overall", report["overall"]), *report["by_provider"].items()):
        tr_list = []
        for row in rows:
            name = row["metric"]
            marker = row["reason"] or f"{row['qualifying_baseline_days']} baseline / {row['qualifying_after_days']} after days"
            star = ' <span class="pill pill-info">primary</span>' if name == primary else ""
            tr_list.append(
                f"<tr>"
                f'<td class="mono">{_esc(name)}{star}</td>'
                f'<td class="num mono">{_esc(fmt(row["before"], name))}</td>'
                f'<td class="num mono">{_esc(fmt(row["after"], name))}</td>'
                f'<td><span class="pill {_pill_class(row["verdict"])}">{_esc(row["verdict"])}</span>'
                f'<div class="subline">{_esc(row["role"])} · {_esc(marker)}</div></td>'
                f"</tr>"
            )
        table_html = (
            '<div class="table-wrap"><table><thead><tr><th>Metric</th><th class="num">Before</th>'
            '<th class="num">After</th><th>Verdict &amp; detail</th></tr></thead>'
            f'<tbody>{"".join(tr_list)}</tbody></table></div>'
        )
        if title == "Overall":
            tables.append(
                f'<section class="section"><div class="section-head"><h2>{_esc(title)}</h2></div>'
                f'{table_html}</section>'
            )
        else:
            changed = sum(row["verdict"] in ("improved", "regressed", "moved") for row in rows)
            tables.append(_collapsible_section(title, f"{changed} changed · {len(rows)} metrics", table_html))

    header = (
        f'<header class="header">'
        f'<div><div class="brand"><h1>HARNESS DOCTOR <span class="mono muted">v{_esc(__version__)}</span></h1>'
        f'<span class="pill pill-info">DELTA</span></div>'
        f'<div class="meta"><span>Before vs After window comparison'
        + (f" · Primary metric: <strong>{_esc(primary)}</strong>" if primary else "")
        + f'</span></div></div>'
        f'<div class="badges"><span class="pill pill-info">Offline</span><span class="pill">Zero script</span>'
        f'<span class="pill">Redacted</span></div></header>'
    )

    body = "\n".join([header, banner, f'<div class="grid-2">{"".join(side_cards)}</div>', badges, *tables])
    return _html_shell(f"Harness Doctor {__version__} · Delta", body)
