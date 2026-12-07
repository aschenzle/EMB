#!/usr/bin/env python3
"""Generate browser-friendly SVG and interactive HTML line-coverage graphs from comparison-summary.csv.

Example:
    python scripts/plot-wb-comparison.py
    python scripts/plot-wb-comparison.py --input results/comparison-summary.csv --format both
    python scripts/plot-wb-comparison.py --app gdpr-kv pn-mandate --format svg
"""

import argparse
import csv
import html
import json
import math
import os
import shutil
import statistics
import subprocess
import sys
import webbrowser
from collections import defaultdict
from pathlib import Path


PROJECT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_INPUT = PROJECT_DIR / "results" / "comparison-summary.csv"

MODE_ORDER = {
    "no-ddb-heuristics": 0,
    "no-ddb-heuristics-extra-phase-budget-default": 1,
    "no-ddb-heuristics-extra-phase-budget-0.5": 2,
    "ddb-heuristics-no-insertions": 3,
    "ddb-heuristics-no-insertions-extra-phase-budget-default": 4,
    "ddb-heuristics-no-insertions-extra-phase-budget-0.5": 5,
    "ddb-heuristics-with-insertions": 6,
    "ddb-heuristics-with-insertions-extra-phase-budget-default": 7,
    "ddb-heuristics-with-insertions-extra-phase-budget-0.5": 8,
}

STRATEGY_STYLES = {
    "no-ddb-heuristics": {
        "label": "No DDB Heuristics (Baseline)",
        "short": "No DDB",
        "color": "#64748b",
        "fill": "#cbd5e1",
        "order": 0,
    },
    "ddb-heuristics-no-insertions": {
        "label": "DDB Heuristics (No Insertions)",
        "short": "DDB (No Ins.)",
        "color": "#2563eb",
        "fill": "#93c5fd",
        "order": 1,
    },
    "ddb-heuristics-with-insertions": {
        "label": "DDB Heuristics + Insertions",
        "short": "DDB + Ins.",
        "color": "#059669",
        "fill": "#6ee7b7",
        "order": 2,
    },
}

FALLBACK_PALETTE = (
    ("#7c3aed", "#c4b5fd"),
    ("#d97706", "#fcd34d"),
    ("#dc2626", "#fca5a5"),
    ("#0891b2", "#67e8f9"),
)

BUDGET_LABELS = {
    "standard": "standard",
    "extra-phase-budget-default": "budget=default",
    "extra-phase-budget-0.5": "budget=0.5",
}


def decompose_mode(mode_name):
    """Split a mode identifier into (strategy_key, budget_key) for grouping and display."""
    for suffix in ("-extra-phase-budget-0.5", "-extra-phase-budget-default"):
        if mode_name.endswith(suffix):
            return mode_name[: -len(suffix)], suffix[1:]
    return mode_name, "standard"


def strategy_style(strategy_key, extra_index=0):
    """Return display label and colors for a strategy key."""
    if strategy_key in STRATEGY_STYLES:
        return STRATEGY_STYLES[strategy_key]
    color, fill = FALLBACK_PALETTE[extra_index % len(FALLBACK_PALETTE)]
    return {
        "label": strategy_key,
        "short": strategy_key,
        "color": color,
        "fill": fill,
        "order": 100 + extra_index,
    }


def format_mode_label(mode_name):
    """Produce a concise, human-readable label for a mode row."""
    strategy, budget = decompose_mode(mode_name)
    short = strategy_style(strategy)["short"]
    budget_tag = BUDGET_LABELS.get(budget, budget)
    return f"{short} ({budget_tag})"


def mode_sort_key(mode_name):
    """Sort modes consistently by strategy first, then budget variant."""
    if mode_name in MODE_ORDER:
        return (0, MODE_ORDER[mode_name], mode_name.lower())
    strategy, budget = decompose_mode(mode_name)
    style = strategy_style(strategy)
    budget_rank = {"standard": 0, "extra-phase-budget-default": 1, "extra-phase-budget-0.5": 2}.get(budget, 9)
    return (1, style["order"], budget_rank, mode_name.lower())


def safe_float(value):
    """Parse a float or return None if blank/invalid."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = float(text)
        return parsed if math.isfinite(parsed) else None
    except ValueError:
        return None


def safe_int(value):
    """Parse an int or return None if blank/invalid."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return int(float(text))
    except ValueError:
        return None


def quantile(sorted_values, q):
    """Compute linear-interpolated quantile (q in [0, 1]) on a non-empty sorted sequence."""
    if len(sorted_values) == 1:
        return sorted_values[0]
    pos = (len(sorted_values) - 1) * q
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return sorted_values[lo]
    frac = pos - lo
    return sorted_values[lo] * (1.0 - frac) + sorted_values[hi] * frac


def summarize_values(values):
    """Return distribution statistics for a non-empty list of floats."""
    ordered = sorted(values)
    n = len(ordered)
    q1 = quantile(ordered, 0.25)
    med = quantile(ordered, 0.5)
    q3 = quantile(ordered, 0.75)
    mean = statistics.mean(ordered)
    sd = statistics.stdev(ordered) if n >= 2 else 0.0
    return {
        "n": n,
        "min": ordered[0],
        "q1": q1,
        "median": med,
        "q3": q3,
        "iqr": q3 - q1,
        "max": ordered[-1],
        "mean": mean,
        "sd": sd,
    }


def load_summary_csv(csv_path, app_filter=None, budget_filter="all"):
    """Load comparison-summary.csv rows and normalize numeric fields."""
    if not csv_path.is_file():
        raise SystemExit(f"Summary CSV does not exist: {csv_path}")

    with csv_path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames or "app" not in reader.fieldnames or "mode" not in reader.fieldnames:
            raise SystemExit(f"Invalid summary CSV (expected 'app' and 'mode' columns): {csv_path}")
        raw_rows = list(reader)

    if not raw_rows:
        raise SystemExit(f"Summary CSV is empty: {csv_path}")

    allowed_apps = set(app_filter) if app_filter else None
    records = []
    missing_records = []

    for row in raw_rows:
        app = (row.get("app") or "").strip()
        mode = (row.get("mode") or "").strip()
        if not app or not mode:
            continue
        if allowed_apps and app not in allowed_apps:
            continue

        strategy, budget = decompose_mode(mode)
        if budget_filter == "0.5" and budget != "extra-phase-budget-0.5":
            continue
        if budget_filter == "default" and budget != "extra-phase-budget-default":
            continue
        if budget_filter == "standard" and budget != "standard":
            continue

        covered_lines = safe_int(row.get("coveredLines"))
        total_lines = safe_int(row.get("numberOfLines"))
        line_pct = safe_float(row.get("lineCoveragePct"))
        if line_pct is None and covered_lines is not None and total_lines:
            line_pct = round(100.0 * covered_lines / total_lines, 2)

        entry = {
            "app": app,
            "cycle": safe_int(row.get("cycle")),
            "mode": mode,
            "strategy": strategy,
            "budget": budget,
            "seed": (row.get("seed") or "").strip(),
            "status": (row.get("statistics_status") or "").strip() or "unknown",
            "exit_code": (row.get("evomaster_exit_code") or "").strip(),
            "warnings": (row.get("warnings") or "").strip(),
            "error": (row.get("error") or "").strip(),
            "lineCoveragePct": line_pct,
            "coveredLines": covered_lines,
            "numberOfLines": total_lines,
            "branchCoveragePct": safe_float(row.get("branchCoveragePct")),
            "coveredBranches": safe_int(row.get("coveredBranches")),
            "numberOfBranches": safe_int(row.get("numberOfBranches")),
            "covered2xx": safe_int(row.get("covered2xx")),
            "distinct500Faults": safe_int(row.get("distinct500Faults")),
            "potentialFaults": safe_int(row.get("potentialFaults")),
            "evaluatedTests": safe_int(row.get("evaluatedTests")),
            "generatedTests": safe_int(row.get("generatedTests")),
            "ddbEvalCount": safe_int(row.get("dynamoDbHeuristicsEvaluationCount")),
            "ddbInsertedRecords": safe_int(row.get("dynamoDbInsertedRecords")),
        }

        if line_pct is None:
            missing_records.append(entry)
        else:
            records.append(entry)

    if not records:
        raise SystemExit("No valid lineCoveragePct rows matched the selected filters.")

    return records, missing_records


def nice_ticks(min_val, max_val, target_ticks=5):
    """Compute human-friendly axis bounds and tick marks."""
    if math.isclose(min_val, max_val):
        pad = max(1.0, abs(min_val) * 0.05)
        min_val -= pad
        max_val += pad
    span = max_val - min_val
    padded_min = max(0.0, min_val - span * 0.08)
    padded_max = min(100.0, max_val + span * 0.08) if max_val <= 100.0 else max_val + span * 0.08
    raw_step = (padded_max - padded_min) / max(2, target_ticks - 1)
    magnitude = 10 ** math.floor(math.log10(raw_step))
    residual = raw_step / magnitude
    if residual <= 1.2:
        step = 1.0 * magnitude
    elif residual <= 2.5:
        step = 2.0 * magnitude
    elif residual <= 5.0:
        step = 5.0 * magnitude
    else:
        step = 10.0 * magnitude

    axis_min = math.floor(padded_min / step) * step
    axis_max = math.ceil(padded_max / step) * step
    if min_val >= 0.0:
        axis_min = max(0.0, axis_min)
    if max_val <= 100.0:
        axis_max = min(100.0, axis_max)
    if axis_max <= axis_min:
        axis_max = axis_min + step

    ticks = []
    cur = axis_min
    while cur <= axis_max + step * 1e-6:
        ticks.append(round(cur, 4))
        cur += step
    return axis_min, axis_max, ticks


def deterministic_jitter(index, count, amplitude):
    """Return a reproducible vertical offset in [-amplitude, +amplitude] to separate overlapping points."""
    if count <= 1:
        return 0.0
    # Golden-ratio quasi-random sequence keeps points readable without random flicker.
    frac = ((index * 0.6180339887498949) % 1.0) - 0.5
    return frac * 2.0 * amplitude


def build_app_groups(records, missing_records):
    """Group records by app -> mode, compute stats and delta vs matching baseline."""
    by_app = defaultdict(lambda: defaultdict(list))
    missing_by_app = defaultdict(lambda: defaultdict(int))
    lines_by_app = {}

    for rec in records:
        by_app[rec["app"]][rec["mode"]].append(rec)
        if rec["numberOfLines"]:
            lines_by_app[rec["app"]] = rec["numberOfLines"]
    for rec in missing_records:
        missing_by_app[rec["app"]][rec["mode"]] += 1

    groups = []
    for app in sorted(by_app, key=str.lower):
        mode_map = by_app[app]
        sorted_modes = sorted(mode_map.keys(), key=mode_sort_key)

        # Lookup baseline median per budget (fallback to any no-ddb-heuristics median in this app)
        baseline_by_budget = {}
        fallback_baseline = None
        for mode_name in sorted_modes:
            strategy, budget = decompose_mode(mode_name)
            if strategy == "no-ddb-heuristics":
                med = statistics.median(r["lineCoveragePct"] for r in mode_map[mode_name])
                baseline_by_budget[budget] = med
                if fallback_baseline is None:
                    fallback_baseline = med

        mode_entries = []
        for mode_name in sorted_modes:
            recs = sorted(mode_map[mode_name], key=lambda r: (r["cycle"] or 0, r["lineCoveragePct"]))
            values = [r["lineCoveragePct"] for r in recs]
            stats = summarize_values(values)
            strategy, budget = decompose_mode(mode_name)
            baseline_med = baseline_by_budget.get(budget, fallback_baseline)
            delta_pp = None if baseline_med is None else (stats["median"] - baseline_med)
            mode_entries.append({
                "mode": mode_name,
                "label": format_mode_label(mode_name),
                "strategy": strategy,
                "budget": budget,
                "style": strategy_style(strategy),
                "records": recs,
                "stats": stats,
                "missing": missing_by_app[app].get(mode_name, 0),
                "delta_pp": delta_pp,
            })

        total_valid = sum(m["stats"]["n"] for m in mode_entries)
        total_missing = sum(m["missing"] for m in mode_entries)
        all_vals = [r["lineCoveragePct"] for m in mode_entries for r in m["records"]]
        groups.append({
            "app": app,
            "total_lines": lines_by_app.get(app),
            "total_valid": total_valid,
            "total_missing": total_missing,
            "min_val": min(all_vals),
            "max_val": max(all_vals),
            "modes": mode_entries,
        })
    return groups


def render_standalone_svg(groups, source_name, shared_scale=False):
    """Render a crisp, standalone multi-panel SVG grouped by Application -> Mode."""
    cols = 2 if len(groups) > 1 else 1
    panel_w = 700
    col_gap = 28
    row_gap = 26
    outer_pad_x = 28
    header_h = 124 if cols == 1 else 104
    footer_h = 34

    panel_pad_top = 46
    panel_pad_bottom = 36
    row_h = 36
    label_col_w = 196
    stat_col_w = 180
    plot_pad_right = 14
    plot_w = panel_w - label_col_w - stat_col_w - plot_pad_right

    global_min = min(g["min_val"] for g in groups)
    global_max = max(g["max_val"] for g in groups)
    shared_bounds = nice_ticks(global_min, global_max, target_ticks=6)

    # Pair groups into grid rows so each row gets the height of its taller panel.
    grid_rows = [groups[i : i + cols] for i in range(0, len(groups), cols)]
    row_heights = []
    for row_groups in grid_rows:
        max_modes = max(len(g["modes"]) for g in row_groups)
        row_heights.append(panel_pad_top + max_modes * row_h + panel_pad_bottom)

    total_w = outer_pad_x * 2 + cols * panel_w + (cols - 1) * col_gap
    total_h = header_h + sum(row_heights) + max(0, len(row_heights) - 1) * row_gap + footer_h

    total_runs = sum(g["total_valid"] for g in groups)
    total_missing = sum(g["total_missing"] for g in groups)

    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {total_w} {total_h}" '
        f'width="{total_w}" height="{total_h}" role="img" '
        f'aria-label="Line coverage by mode grouped by application">',
        "<style>",
        "  text { font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Arial, sans-serif; }",
        "  .title { font-size: 20px; font-weight: 700; fill: #0f172a; }",
        "  .subtitle { font-size: 12.5px; fill: #475569; }",
        "  .legend-text { font-size: 11.5px; fill: #334155; }",
        "  .panel-bg { fill: #ffffff; stroke: #cbd5e1; stroke-width: 1; rx: 10; }",
        "  .panel-title { font-size: 14.5px; font-weight: 700; fill: #0f172a; }",
        "  .panel-meta { font-size: 11px; fill: #64748b; }",
        "  .gridline { stroke: #e2e8f0; stroke-width: 1; }",
        "  .axis-line { stroke: #94a3b8; stroke-width: 1; }",
        "  .tick-label { font-size: 10.5px; fill: #475569; }",
        "  .mode-label { font-size: 11.5px; font-weight: 500; fill: #1e293b; }",
        "  .stat-label { font-size: 11px; fill: #334155; font-variant-numeric: tabular-nums; }",
        "  .delta-pos { fill: #047857; font-weight: 600; }",
        "  .delta-neg { fill: #b91c1c; font-weight: 600; }",
        "  .delta-base { fill: #64748b; }",
        "  .row-stripe { fill: #f8fafc; }",
        "  .footer { font-size: 11px; fill: #64748b; }",
        "</style>",
        f'<rect width="{total_w}" height="{total_h}" fill="#f1f5f9"/>',
        f'<text x="{outer_pad_x}" y="34" class="title">Line Coverage by Mode (Grouped by Application)</text>',
        (
            f'<text x="{outer_pad_x}" y="54" class="subtitle">'
            f'Source: {html.escape(source_name)} | {len(groups)} apps | {total_runs} valid runs'
            + (f' | {total_missing} missing' if total_missing else '')
            + (' | Shared X-axis' if shared_scale else ' | Zoomed X-axis per app')
            + "</text>"
        ),
    ]

    # Legend row
    lx = outer_pad_x
    ly = 76
    for key in ("no-ddb-heuristics", "ddb-heuristics-no-insertions", "ddb-heuristics-with-insertions"):
        st = STRATEGY_STYLES[key]
        parts.append(f'<rect x="{lx}" y="{ly - 9}" width="12" height="12" rx="2" fill="{st["fill"]}" stroke="{st["color"]}" stroke-width="1.5"/>')
        parts.append(f'<text x="{lx + 18}" y="{ly + 1}" class="legend-text">{html.escape(st["label"])}</text>')
        lx += 225 if key != "no-ddb-heuristics" else 215
    # Boxplot glyph guide
    if cols == 1:
        lx = outer_pad_x
        ly = 98
    parts.append(f'<line x1="{lx}" y1="{ly - 3}" x2="{lx + 24}" y2="{ly - 3}" stroke="#334155" stroke-width="1.5"/>')
    parts.append(f'<rect x="{lx + 6}" y="{ly - 8}" width="12" height="10" fill="#cbd5e1" stroke="#334155" stroke-width="1.4"/>')
    parts.append(f'<line x1="{lx + 12}" y1="{ly - 9}" x2="{lx + 12}" y2="{ly + 3}" stroke="#0f172a" stroke-width="2.2"/>')
    parts.append(f'<polygon points="{lx + 34},{ly - 7} {lx + 38},{ly - 3} {lx + 34},{ly + 1} {lx + 30},{ly - 3}" fill="#ffffff" stroke="#0f172a" stroke-width="1.3"/>')
    parts.append(f'<text x="{lx + 46}" y="{ly + 1}" class="legend-text">Box=IQR, Bar=Median, Diamond=Mean, Dots=Cycles</text>')

    cur_y = header_h
    for row_idx, row_groups in enumerate(grid_rows):
        panel_h = row_heights[row_idx]
        for col_idx, grp in enumerate(row_groups):
            px = outer_pad_x + col_idx * (panel_w + col_gap)
            py = cur_y
            parts.append(f'<rect x="{px}" y="{py}" width="{panel_w}" height="{panel_h}" rx="10" class="panel-bg"/>')

            lines_note = f"{grp['total_lines']} lines" if grp["total_lines"] else "lines N/A"
            missing_note = f", {grp['total_missing']} missing" if grp["total_missing"] else ""
            parts.append(f'<text x="{px + 16}" y="{py + 25}" class="panel-title">{html.escape(grp["app"])}</text>')
            parts.append(
                f'<text x="{px + panel_w - 16}" y="{py + 25}" text-anchor="end" class="panel-meta">'
                f'{lines_note} | {grp["total_valid"]} runs{missing_note}</text>'
            )

            axis_min, axis_max, ticks = shared_bounds if shared_scale else nice_ticks(grp["min_val"], grp["max_val"], target_ticks=5)
            plot_x0 = px + label_col_w
            plot_x1 = plot_x0 + plot_w
            plot_y0 = py + panel_pad_top
            plot_y1 = plot_y0 + len(grp["modes"]) * row_h

            def x_of(val):
                if axis_max == axis_min:
                    return (plot_x0 + plot_x1) / 2.0
                return plot_x0 + (val - axis_min) / (axis_max - axis_min) * plot_w

            # Alternating row stripes and mode rows
            for m_idx in range(len(grp["modes"])):
                ry = plot_y0 + m_idx * row_h
                if m_idx % 2 == 1:
                    parts.append(f'<rect x="{px + 8}" y="{ry}" width="{panel_w - 16}" height="{row_h}" rx="4" class="row-stripe"/>')

            # Gridlines and X-axis ticks
            for t in ticks:
                tx = x_of(t)
                parts.append(f'<line x1="{tx:.2f}" y1="{plot_y0}" x2="{tx:.2f}" y2="{plot_y1}" class="gridline"/>')
                if abs(t - round(t)) < 1e-6:
                    tick_str = f"{t:.0f}%"
                elif abs(t * 10 - round(t * 10)) < 1e-6:
                    tick_str = f"{t:.1f}%"
                else:
                    tick_str = f"{t:.2f}%"
                parts.append(f'<text x="{tx:.2f}" y="{plot_y1 + 16}" text-anchor="middle" class="tick-label">{tick_str}</text>')
            parts.append(f'<line x1="{plot_x0}" y1="{plot_y1}" x2="{plot_x1}" y2="{plot_y1}" class="axis-line"/>')

            for m_idx, m in enumerate(grp["modes"]):
                cy = plot_y0 + m_idx * row_h + row_h / 2.0
                st = m["style"]
                s = m["stats"]

                # Mode label on left
                parts.append(
                    f'<text x="{plot_x0 - 10}" y="{cy + 4:.2f}" text-anchor="end" class="mode-label">'
                    f'{html.escape(m["label"])}</text>'
                )

                # Whiskers (min -> max)
                x_min = x_of(s["min"])
                x_max = x_of(s["max"])
                x_q1 = x_of(s["q1"])
                x_med = x_of(s["median"])
                x_q3 = x_of(s["q3"])
                x_mean = x_of(s["mean"])
                box_w = max(2.0, x_q3 - x_q1)
                box_x = x_q1 if x_q3 - x_q1 >= 2.0 else x_med - 1.0

                parts.append(f'<line x1="{x_min:.2f}" y1="{cy:.2f}" x2="{x_max:.2f}" y2="{cy:.2f}" stroke="{st["color"]}" stroke-width="1.6"/>')
                parts.append(f'<line x1="{x_min:.2f}" y1="{cy - 5:.2f}" x2="{x_min:.2f}" y2="{cy + 5:.2f}" stroke="{st["color"]}" stroke-width="1.6"/>')
                parts.append(f'<line x1="{x_max:.2f}" y1="{cy - 5:.2f}" x2="{x_max:.2f}" y2="{cy + 5:.2f}" stroke="{st["color"]}" stroke-width="1.6"/>')

                # IQR box
                parts.append(
                    f'<rect x="{box_x:.2f}" y="{cy - 8:.2f}" width="{box_w:.2f}" height="16" rx="2" '
                    f'fill="{st["fill"]}" fill-opacity="0.72" stroke="{st["color"]}" stroke-width="1.6">'
                    f'<title>{html.escape(grp["app"])} | {html.escape(m["mode"])}\n'
                    f'n={s["n"]}, median={s["median"]:.2f}%, mean={s["mean"]:.2f}%, '
                    f'IQR={s["q1"]:.2f}%-{s["q3"]:.2f}%, min-max={s["min"]:.2f}%-{s["max"]:.2f}%</title></rect>'
                )

                # Median bar
                parts.append(
                    f'<line x1="{x_med:.2f}" y1="{cy - 9.5:.2f}" x2="{x_med:.2f}" y2="{cy + 9.5:.2f}" '
                    f'stroke="#0f172a" stroke-width="2.4"/>'
                )

                # Individual cycle dots with slight vertical jitter
                n_recs = len(m["records"])
                for r_idx, rec in enumerate(m["records"]):
                    rx = x_of(rec["lineCoveragePct"])
                    ry = cy + deterministic_jitter(r_idx, n_recs, 5.5)
                    tip = (
                        f'{grp["app"]} | cycle {rec["cycle"]} | {m["mode"]}\n'
                        f'lineCoveragePct: {rec["lineCoveragePct"]:.2f}% '
                        f'({rec["coveredLines"]}/{rec["numberOfLines"]})\n'
                        f'branchCoveragePct: {rec["branchCoveragePct"]}% | '
                        f'covered2xx: {rec["covered2xx"]} | 500s: {rec["distinct500Faults"]}'
                    )
                    parts.append(
                        f'<circle cx="{rx:.2f}" cy="{ry:.2f}" r="2.7" '
                        f'fill="{st["color"]}" fill-opacity="0.88" stroke="#ffffff" stroke-width="0.7">'
                        f'<title>{html.escape(tip)}</title></circle>'
                    )

                # Mean diamond marker on top so it remains legible
                parts.append(
                    f'<polygon points="{x_mean:.2f},{cy - 4.2:.2f} {x_mean + 4.2:.2f},{cy:.2f} '
                    f'{x_mean:.2f},{cy + 4.2:.2f} {x_mean - 4.2:.2f},{cy:.2f}" '
                    f'fill="#ffffff" stroke="#0f172a" stroke-width="1.3">'
                    f'<title>Mean: {s["mean"]:.2f}%</title></polygon>'
                )

                # Right-side numeric summary + delta vs baseline
                if m["strategy"] == "no-ddb-heuristics" or m["delta_pp"] is None:
                    delta_span = '<tspan class="delta-base">base</tspan>'
                elif m["delta_pp"] >= 0:
                    delta_span = f'<tspan class="delta-pos">+{m["delta_pp"]:.2f}pp</tspan>'
                else:
                    delta_span = f'<tspan class="delta-neg">{m["delta_pp"]:.2f}pp</tspan>'

                miss_txt = f"+{m['missing']}m" if m["missing"] else ""
                parts.append(
                    f'<text x="{plot_x1 + 10}" y="{cy + 4:.2f}" class="stat-label">'
                    f'{s["median"]:.2f}% (n={s["n"]}{miss_txt}) {delta_span}</text>'
                )

        cur_y += panel_h + row_gap

    parts.append(
        f'<text x="{outer_pad_x}" y="{total_h - 12}" class="footer">'
        'Hover any box or dot for cycle details (seed, covered lines, branches, 2xx, faults). '
        'Delta (pp) is percentage-point median gain vs matching No-DDB baseline.</text>'
    )
    parts.append("</svg>")
    return "\n".join(parts)


def render_interactive_html(records, missing_records, source_name):
    """Render a self-contained browser HTML report with interactive grouping, filters, SVG charts, and stats table."""
    payload = {
        "source": source_name,
        "records": records,
        "missing": missing_records,
    }
    data_json = json.dumps(payload, separators=(",", ":")).replace("</", "<\\/")

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Line Coverage by Mode — {html.escape(source_name)}</title>
<style>
  :root {{
    --bg: #f1f5f9;
    --card: #ffffff;
    --border: #cbd5e1;
    --text: #0f172a;
    --muted: #475569;
    --subtle: #64748b;
    --accent: #2563eb;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    padding: 20px 24px 40px;
    background: var(--bg);
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Arial, sans-serif;
    line-height: 1.45;
  }}
  header {{
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: flex-end;
    gap: 12px;
    margin-bottom: 16px;
  }}
  h1 {{ margin: 0; font-size: 22px; font-weight: 700; }}
  .subtitle {{ color: var(--muted); font-size: 13px; margin-top: 4px; }}
  .kpi-row {{
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(175px, 1fr));
    gap: 12px;
    margin-bottom: 16px;
  }}
  .kpi {{
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 12px 14px;
  }}
  .kpi-label {{ font-size: 11.5px; color: var(--subtle); text-transform: uppercase; letter-spacing: 0.04em; }}
  .kpi-value {{ font-size: 22px; font-weight: 700; margin-top: 2px; font-variant-numeric: tabular-nums; }}
  .kpi-sub {{ font-size: 11.5px; color: var(--muted); margin-top: 2px; }}
  .controls {{
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 12px 16px;
    margin-bottom: 16px;
    display: flex;
    flex-wrap: wrap;
    gap: 14px 20px;
    align-items: center;
  }}
  .ctrl-group {{ display: flex; flex-direction: column; gap: 4px; }}
  .ctrl-group label {{ font-size: 11px; font-weight: 600; color: var(--subtle); text-transform: uppercase; letter-spacing: 0.04em; }}
  select, button {{
    font: inherit;
    font-size: 13px;
    padding: 6px 10px;
    border-radius: 6px;
    border: 1px solid var(--border);
    background: #fff;
    color: var(--text);
    cursor: pointer;
  }}
  button.primary {{
    background: var(--accent);
    color: #fff;
    border-color: var(--accent);
    font-weight: 600;
  }}
  button.primary:hover {{ background: #1d4ed8; }}
  .app-pills {{ display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }}
  .pill {{
    font-size: 12px;
    padding: 4px 10px;
    border-radius: 999px;
    border: 1px solid var(--border);
    background: #f8fafc;
    color: var(--muted);
    cursor: pointer;
    user-select: none;
  }}
  .pill.active {{
    background: #dbeafe;
    border-color: #60a5fa;
    color: #1e40af;
    font-weight: 600;
  }}
  .legend-bar {{
    display: flex;
    flex-wrap: wrap;
    gap: 16px;
    align-items: center;
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 10px 16px;
    margin-bottom: 16px;
    font-size: 12.5px;
    color: var(--muted);
  }}
  .legend-item {{ display: inline-flex; align-items: center; gap: 7px; }}
  .swatch {{ width: 13px; height: 13px; border-radius: 3px; border: 2px solid; display: inline-block; }}
  .charts-grid {{
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(560px, 1fr));
    gap: 16px;
    margin-bottom: 22px;
  }}
  .charts-grid.single-col {{
    grid-template-columns: 1fr;
  }}
  .panel {{
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 12px 14px 10px;
    overflow-x: auto;
  }}
  .panel-header {{
    display: flex;
    justify-content: space-between;
    align-items: baseline;
    gap: 8px;
    margin-bottom: 6px;
  }}
  .panel-header h2 {{ margin: 0; font-size: 15.5px; }}
  .panel-meta {{ font-size: 12px; color: var(--subtle); }}
  .panel svg {{ width: 100%; height: auto; display: block; }}
  .table-card {{
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 14px 16px;
    overflow-x: auto;
  }}
  .table-card h2 {{ margin: 0 0 10px; font-size: 16px; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 12.5px; font-variant-numeric: tabular-nums; }}
  th, td {{ padding: 7px 10px; border-bottom: 1px solid #e2e8f0; text-align: left; white-space: nowrap; }}
  th {{ background: #f8fafc; color: var(--muted); font-weight: 600; position: sticky; top: 0; }}
  td.num, th.num {{ text-align: right; }}
  .pos {{ color: #047857; font-weight: 600; }}
  .neg {{ color: #b91c1c; font-weight: 600; }}
  .tooltip {{
    position: fixed;
    pointer-events: none;
    background: rgba(15, 23, 42, 0.95);
    color: #f8fafc;
    padding: 9px 12px;
    border-radius: 8px;
    font-size: 12px;
    line-height: 1.45;
    box-shadow: 0 8px 24px rgba(15, 23, 42, 0.25);
    z-index: 9999;
    display: none;
    max-width: 340px;
  }}
  .tooltip .tt-title {{ font-weight: 700; margin-bottom: 4px; color: #fff; }}
  .tooltip .tt-grid {{ display: grid; grid-template-columns: auto auto; gap: 2px 12px; }}
  .tooltip .tt-k {{ color: #94a3b8; }}
  .tooltip .tt-v {{ text-align: right; font-variant-numeric: tabular-nums; }}
  .dot-hit {{ cursor: pointer; }}
</style>
</head>
<body>
<header>
  <div>
    <h1>EvoMaster DynamoDB Experiment Explorer</h1>
    <div class="subtitle" id="subtitle"></div>
  </div>
  <button class="primary" id="downloadSvgBtn" type="button">Download Current View as SVG</button>
</header>

<section class="kpi-row" id="kpis"></section>

<section class="controls">
  <div class="ctrl-group">
    <label for="groupBy">Group By</label>
    <select id="groupBy">
      <option value="app-mode" selected>Application &rarr; Mode (Recommended)</option>
      <option value="paired-delta">Paired &Delta; vs Baseline (pp)</option>
      <option value="mode-app">Mode &rarr; Application</option>
    </select>
  </div>
  <div class="ctrl-group">
    <label for="budgetFilter">Budget Variant</label>
    <select id="budgetFilter">
      <option value="all" selected>All budget variants</option>
      <option value="extra-phase-budget-0.5">extra-phase-budget-0.5 only (all 7 apps)</option>
      <option value="multi-budget">Apps with multiple budgets only</option>
    </select>
  </div>
  <div class="ctrl-group">
    <label for="metricSelect">Metric</label>
    <select id="metricSelect">
      <option value="lineCoveragePct" selected>Line Coverage (%)</option>
      <option value="branchCoveragePct">Branch Coverage (%)</option>
      <option value="coveredLines">Covered Lines (count)</option>
      <option value="covered2xx">Covered 2xx Endpoints</option>
      <option value="distinct500Faults">Distinct 500 Faults</option>
    </select>
  </div>
  <div class="ctrl-group">
    <label for="scaleSelect">X-Axis Scale</label>
    <select id="scaleSelect">
      <option value="zoomed" selected>Zoomed per panel</option>
      <option value="shared">Shared scale across panels</option>
    </select>
  </div>
  <div class="ctrl-group" style="flex: 1 1 280px;">
    <label>Applications</label>
    <div class="app-pills" id="appPills"></div>
  </div>
</section>

<div class="legend-bar">
  <span class="legend-item"><span class="swatch" style="background:#cbd5e1;border-color:#64748b"></span>No DDB Heuristics (Baseline)</span>
  <span class="legend-item"><span class="swatch" style="background:#93c5fd;border-color:#2563eb"></span>DDB Heuristics (No Insertions)</span>
  <span class="legend-item"><span class="swatch" style="background:#6ee7b7;border-color:#059669"></span>DDB Heuristics + Insertions</span>
  <span class="legend-item">Box = Q1&ndash;Q3 &bull; Bold bar = Median &bull; Diamond = Mean &bull; Whiskers = Min&ndash;Max &bull; Dots = Individual cycles</span>
</div>

<main class="charts-grid" id="charts"></main>

<section class="table-card">
  <h2>Summary Statistics Table</h2>
  <table>
    <thead>
      <tr>
        <th>Application</th>
        <th>Mode</th>
        <th class="num">n</th>
        <th class="num">Missing</th>
        <th class="num">Median</th>
        <th class="num">&Delta; vs Base</th>
        <th class="num">Mean &plusmn; SD</th>
        <th class="num">IQR (Q1&ndash;Q3)</th>
        <th class="num">Min&ndash;Max</th>
      </tr>
    </thead>
    <tbody id="summaryBody"></tbody>
  </table>
</section>

<div class="tooltip" id="tooltip"></div>

<script>
const DATA = {data_json};

const MODE_ORDER = {json.dumps(MODE_ORDER)};
const STRATEGIES = {{
  "no-ddb-heuristics": {{ label: "No DDB Heuristics", short: "No DDB", color: "#64748b", fill: "#cbd5e1", order: 0 }},
  "ddb-heuristics-no-insertions": {{ label: "DDB Heuristics (No Ins.)", short: "DDB (No Ins.)", color: "#2563eb", fill: "#93c5fd", order: 1 }},
  "ddb-heuristics-with-insertions": {{ label: "DDB Heuristics + Ins.", short: "DDB + Ins.", color: "#059669", fill: "#6ee7b7", order: 2 }},
}};
const BUDGET_SHORT = {{
  "standard": "standard",
  "extra-phase-budget-default": "budget=default",
  "extra-phase-budget-0.5": "budget=0.5",
}};
const METRIC_META = {{
  lineCoveragePct: {{ label: "Line Coverage (%)", unit: "%", dec: 2, maxBound: 100 }},
  branchCoveragePct: {{ label: "Branch Coverage (%)", unit: "%", dec: 2, maxBound: 100 }},
  coveredLines: {{ label: "Covered Lines", unit: "", dec: 0, maxBound: null }},
  covered2xx: {{ label: "Covered 2xx", unit: "", dec: 0, maxBound: null }},
  distinct500Faults: {{ label: "Distinct 500 Faults", unit: "", dec: 0, maxBound: null }},
}};

const allApps = [...new Set(DATA.records.map(r => r.app))].sort((a, b) => a.localeCompare(b));
const selectedApps = new Set(allApps);

function modeSort(a, b) {{
  const oa = MODE_ORDER[a] ?? 999;
  const ob = MODE_ORDER[b] ?? 999;
  return oa !== ob ? oa - ob : a.localeCompare(b);
}}

function formatMode(mode) {{
  const r = DATA.records.find(x => x.mode === mode);
  if (!r) return mode;
  const st = STRATEGIES[r.strategy]?.short || r.strategy;
  const b = BUDGET_SHORT[r.budget] || r.budget;
  return `${{st}} (${{b}})`;
}}

function quantile(sorted, q) {{
  if (sorted.length === 1) return sorted[0];
  const pos = (sorted.length - 1) * q;
  const lo = Math.floor(pos), hi = Math.ceil(pos);
  return lo === hi ? sorted[lo] : sorted[lo] * (1 - (pos - lo)) + sorted[hi] * (pos - lo);
}}

function summarize(values) {{
  const sorted = [...values].sort((a, b) => a - b);
  const n = sorted.length;
  const mean = sorted.reduce((a, b) => a + b, 0) / n;
  const variance = n >= 2 ? sorted.reduce((acc, v) => acc + (v - mean) ** 2, 0) / (n - 1) : 0;
  return {{
    n,
    min: sorted[0],
    q1: quantile(sorted, 0.25),
    median: quantile(sorted, 0.5),
    q3: quantile(sorted, 0.75),
    max: sorted[n - 1],
    mean,
    sd: Math.sqrt(variance),
  }};
}}

function niceTicks(minVal, maxVal, maxBound = null, allowNegative = false) {{
  if (Math.abs(maxVal - minVal) < 1e-9) {{
    const pad = Math.max(1, Math.abs(minVal) * 0.05);
    minVal -= pad;
    maxVal += pad;
  }}
  const span = maxVal - minVal;
  let pMin = allowNegative ? minVal - span * 0.08 : Math.max(0, minVal - span * 0.08);
  let pMax = maxBound !== null && maxVal <= maxBound ? Math.min(maxBound, maxVal + span * 0.08) : maxVal + span * 0.08;
  const rawStep = (pMax - pMin) / 4;
  const mag = 10 ** Math.floor(Math.log10(rawStep));
  const res = rawStep / mag;
  const step = (res <= 1.2 ? 1 : res <= 2.5 ? 2 : res <= 5 ? 5 : 10) * mag;
  let axisMin = Math.floor(pMin / step) * step;
  let axisMax = Math.ceil(pMax / step) * step;
  if (!allowNegative && minVal >= 0) axisMin = Math.max(0, axisMin);
  if (maxBound !== null && maxVal <= maxBound) axisMax = Math.min(maxBound, axisMax);
  if (axisMax <= axisMin) axisMax = axisMin + step;
  const ticks = [];
  for (let t = axisMin; t <= axisMax + step * 1e-6; t += step) ticks.push(Number(t.toFixed(4)));
  return {{ axisMin, axisMax, ticks }};
}}

function jitter(i, n, amp) {{
  if (n <= 1) return 0;
  return (((i * 0.6180339887498949) % 1) - 0.5) * 2 * amp;
}}

function esc(s) {{
  return String(s).replace(/[&<>"']/g, c => ({{"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}}[c]));
}}

function buildAppPills() {{
  const el = document.getElementById("appPills");
  el.innerHTML = "";
  const allBtn = document.createElement("span");
  allBtn.className = "pill" + (selectedApps.size === allApps.length ? " active" : "");
  allBtn.textContent = "All";
  allBtn.onclick = () => {{
    if (selectedApps.size === allApps.length) return;
    allApps.forEach(a => selectedApps.add(a));
    render();
  }};
  el.appendChild(allBtn);

  for (const app of allApps) {{
    const p = document.createElement("span");
    p.className = "pill" + (selectedApps.has(app) ? " active" : "");
    p.textContent = app;
    p.onclick = () => {{
      if (selectedApps.has(app)) {{
        if (selectedApps.size > 1) selectedApps.delete(app);
      }} else {{
        selectedApps.add(app);
      }}
      render();
    }};
    el.appendChild(p);
  }}
}}

function getFilteredData() {{
  const budgetFilter = document.getElementById("budgetFilter").value;
  const metric = document.getElementById("metricSelect").value;
  const multiBudgetApps = new Set(
    allApps.filter(a => new Set(DATA.records.filter(r => r.app === a).map(r => r.budget)).size > 1)
  );
  const filterFn = r => {{
    if (!selectedApps.has(r.app)) return false;
    if (budgetFilter === "extra-phase-budget-0.5" && r.budget !== "extra-phase-budget-0.5") return false;
    if (budgetFilter === "multi-budget" && !multiBudgetApps.has(r.app)) return false;
    return true;
  }};
  return {{
    records: DATA.records.filter(r => filterFn(r) && r[metric] !== null && r[metric] !== undefined),
    missing: DATA.missing.filter(filterFn),
    metric,
  }};
}}

function showTooltip(evt, htmlContent) {{
  const tt = document.getElementById("tooltip");
  tt.innerHTML = htmlContent;
  tt.style.display = "block";
  const pad = 14;
  const left = Math.min(window.innerWidth - tt.offsetWidth - pad, evt.clientX + pad);
  const top = Math.min(window.innerHeight - tt.offsetHeight - pad, evt.clientY + pad);
  tt.style.left = Math.max(8, left) + "px";
  tt.style.top = Math.max(8, top) + "px";
}}

function hideTooltip() {{
  document.getElementById("tooltip").style.display = "none";
}}

function renderBoxplotSvg(rows, bounds, unit, dec, showZeroLine = false, labelW = 196, width = 700) {{
  const statW = 180;
  const padRight = 14;
  const plotW = width - labelW - statW - padRight;
  const rowH = 36;
  const padTop = 10;
  const padBottom = 30;
  const height = padTop + rows.length * rowH + padBottom;
  const x0 = labelW;
  const x1 = x0 + plotW;
  const y0 = padTop;
  const y1 = y0 + rows.length * rowH;

  const xOf = v => bounds.axisMin === bounds.axisMax
    ? (x0 + x1) / 2
    : x0 + ((v - bounds.axisMin) / (bounds.axisMax - bounds.axisMin)) * plotW;

  let svg = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${{width}} ${{height}}">`;
  rows.forEach((_, idx) => {{
    if (idx % 2 === 1) {{
      svg += `<rect x="4" y="${{y0 + idx * rowH}}" width="${{width - 8}}" height="${{rowH}}" rx="4" fill="#f8fafc"/>`;
    }}
  }});

  bounds.ticks.forEach(t => {{
    const tx = xOf(t);
    svg += `<line x1="${{tx.toFixed(2)}}" y1="${{y0}}" x2="${{tx.toFixed(2)}}" y2="${{y1}}" stroke="#e2e8f0" stroke-width="1"/>`;
    const lbl = (Math.abs(t - Math.round(t)) < 1e-6 ? t.toFixed(0) : Math.abs(t * 10 - Math.round(t * 10)) < 1e-6 ? t.toFixed(1) : t.toFixed(2)) + unit;
    svg += `<text x="${{tx.toFixed(2)}}" y="${{y1 + 17}}" text-anchor="middle" font-size="11" fill="#475569">${{lbl}}</text>`;
  }});

  if (showZeroLine && bounds.axisMin < 0 && bounds.axisMax > 0) {{
    const zx = xOf(0);
    svg += `<line x1="${{zx.toFixed(2)}}" y1="${{y0}}" x2="${{zx.toFixed(2)}}" y2="${{y1}}" stroke="#94a3b8" stroke-width="1.5" stroke-dasharray="4 3"/>`;
  }}
  svg += `<line x1="${{x0}}" y1="${{y1}}" x2="${{x1}}" y2="${{y1}}" stroke="#94a3b8" stroke-width="1"/>`;

  rows.forEach((row, idx) => {{
    const cy = y0 + idx * rowH + rowH / 2;
    const s = row.stats;
    const st = row.style;
    const xm = xOf(s.min), xM = xOf(s.max), xq1 = xOf(s.q1), xmed = xOf(s.median), xq3 = xOf(s.q3), xmean = xOf(s.mean);
    const boxW = Math.max(2, xq3 - xq1);
    const boxX = (xq3 - xq1 >= 2) ? xq1 : xmed - 1;

    svg += `<text x="${{x0 - 10}}" y="${{cy + 4}}" text-anchor="end" font-size="11.5" font-weight="500" fill="#1e293b">${{esc(row.label)}}</text>`;
    svg += `<line x1="${{xm.toFixed(2)}}" y1="${{cy}}" x2="${{xM.toFixed(2)}}" y2="${{cy}}" stroke="${{st.color}}" stroke-width="1.6"/>`;
    svg += `<line x1="${{xm.toFixed(2)}}" y1="${{cy - 5}}" x2="${{xm.toFixed(2)}}" y2="${{cy + 5}}" stroke="${{st.color}}" stroke-width="1.6"/>`;
    svg += `<line x1="${{xM.toFixed(2)}}" y1="${{cy - 5}}" x2="${{xM.toFixed(2)}}" y2="${{cy + 5}}" stroke="${{st.color}}" stroke-width="1.6"/>`;

    const boxTip = encodeURIComponent(JSON.stringify({{
      title: `${{row.panelTitle}} — ${{row.label}}`,
      rows: [
        ["n", `${{s.n}}${{row.missing ? ` (+${{row.missing}} missing)` : ""}}`],
        ["Median", `${{s.median.toFixed(dec)}}${{unit}}`],
        ["Mean ± SD", `${{s.mean.toFixed(dec)}} ± ${{s.sd.toFixed(dec)}}${{unit}}`],
        ["Q1 – Q3", `${{s.q1.toFixed(dec)}} – ${{s.q3.toFixed(dec)}}${{unit}}`],
        ["Min – Max", `${{s.min.toFixed(dec)}} – ${{s.max.toFixed(dec)}}${{unit}}`],
      ],
    }}));

    svg += `<rect class="dot-hit" data-tip="${{boxTip}}" x="${{boxX.toFixed(2)}}" y="${{cy - 8}}" width="${{boxW.toFixed(2)}}" height="16" rx="2" fill="${{st.fill}}" fill-opacity="0.72" stroke="${{st.color}}" stroke-width="1.6"/>`;
    svg += `<line x1="${{xmed.toFixed(2)}}" y1="${{cy - 9.5}}" x2="${{xmed.toFixed(2)}}" y2="${{cy + 9.5}}" stroke="#0f172a" stroke-width="2.4"/>`;

    row.points.forEach((pt, pIdx) => {{
      const rx = xOf(pt.value);
      const ry = cy + jitter(pIdx, row.points.length, 5.5);
      const r = pt.record;
      const dotTip = encodeURIComponent(JSON.stringify({{
        title: `${{r.app}} | cycle ${{r.cycle ?? "?"}}`,
        rows: [
          ["Mode", r.mode],
          ["Seed", r.seed || "N/A"],
          ["Line coverage", `${{r.lineCoveragePct?.toFixed(2) ?? "N/A"}}% (${{r.coveredLines ?? "?"}}/${{r.numberOfLines ?? "?"}})`],
          ["Branch coverage", `${{r.branchCoveragePct?.toFixed(2) ?? "N/A"}}%`],
          ["2xx / 500 faults", `${{r.covered2xx ?? "?"}} / ${{r.distinct500Faults ?? "?"}}`],
          ["DDB heuristics evals", `${{r.ddbEvalCount ?? 0}} (ins: ${{r.ddbInsertedRecords ?? 0}})`],
        ].concat(pt.deltaInfo ? [["Δ vs cycle baseline", pt.deltaInfo]] : []),
      }}));
      svg += `<circle class="dot-hit" data-tip="${{dotTip}}" cx="${{rx.toFixed(2)}}" cy="${{ry.toFixed(2)}}" r="2.8" fill="${{st.color}}" fill-opacity="0.9" stroke="#fff" stroke-width="0.7"/>`;
    }});

    svg += `<polygon points="${{xmean.toFixed(2)}},${{cy - 4.2}} ${{(xmean + 4.2).toFixed(2)}},${{cy}} ${{xmean.toFixed(2)}},${{cy + 4.2}} ${{(xmean - 4.2).toFixed(2)}},${{cy}}" fill="#fff" stroke="#0f172a" stroke-width="1.3"/>`;

    let deltaHtml = "";
    if (row.delta !== null && row.delta !== undefined) {{
      const cls = row.delta >= 0 ? "#047857" : "#b91c1c";
      const sign = row.delta >= 0 ? "+" : "";
      deltaHtml = ` <tspan fill="${{cls}}" font-weight="600">${{sign}}${{row.delta.toFixed(dec)}}${{row.deltaUnit || unit}}</tspan>`;
    }} else if (row.isBaseline) {{
      deltaHtml = ` <tspan fill="#64748b">base</tspan>`;
    }}
    const missTxt = row.missing ? `+${{row.missing}}m` : "";
    svg += `<text x="${{x1 + 10}}" y="${{cy + 4}}" font-size="11" fill="#334155">${{s.median.toFixed(dec)}}${{unit}} (n=${{s.n}}${{missTxt}})${{deltaHtml}}</text>`;
  }});
  svg += "</svg>";
  return svg;
}}

function render() {{
  buildAppPills();
  const groupBy = document.getElementById("groupBy").value;
  const scaleMode = document.getElementById("scaleSelect").value;
  const {{ records, missing, metric }} = getFilteredData();
  const meta = METRIC_META[metric];

  document.getElementById("subtitle").textContent =
    `Source: ${{DATA.source}} • Showing ${{records.length}} valid runs` +
    (missing.length ? ` (+${{missing.length}} missing)` : "") +
    ` across ${{new Set(records.map(r => r.app)).size}} apps`;

  const charts = document.getElementById("charts");
  charts.className = "charts-grid" + (groupBy === "paired-delta" ? " single-col" : "");
  charts.innerHTML = "";

  const allVals = records.map(r => r[metric]);
  const globalBounds = allVals.length
    ? niceTicks(Math.min(...allVals), Math.max(...allVals), meta.maxBound, false)
    : {{ axisMin: 0, axisMax: 100, ticks: [0, 25, 50, 75, 100] }};

  // Precompute per-(app, mode) summary rows for KPIs & table
  const appsPresent = [...new Set(records.map(r => r.app))].sort((a, b) => a.localeCompare(b));
  const summaryRows = [];
  const kpiGainsNoIns = [];
  const kpiGainsWithIns = [];

  for (const app of appsPresent) {{
    const appRecs = records.filter(r => r.app === app);
    const modes = [...new Set(appRecs.map(r => r.mode))].sort(modeSort);
    const baseMedByBudget = {{}};
    let fallbackBase = null;
    for (const m of modes) {{
      const mr = appRecs.filter(r => r.mode === m);
      if (mr[0].strategy === "no-ddb-heuristics") {{
        const med = summarize(mr.map(r => r[metric])).median;
        baseMedByBudget[mr[0].budget] = med;
        if (fallbackBase === null) fallbackBase = med;
      }}
    }}
    for (const m of modes) {{
      const mr = appRecs.filter(r => r.mode === m);
      const st = STRATEGIES[mr[0].strategy] || {{ label: mr[0].strategy, color: "#7c3aed", fill: "#c4b5fd" }};
      const stats = summarize(mr.map(r => r[metric]));
      const baseMed = baseMedByBudget[mr[0].budget] ?? fallbackBase;
      const delta = mr[0].strategy === "no-ddb-heuristics" || baseMed === null ? null : stats.median - baseMed;
      const missCount = missing.filter(x => x.app === app && x.mode === m).length;
      if (delta !== null && mr[0].budget === "extra-phase-budget-0.5") {{
        if (mr[0].strategy === "ddb-heuristics-no-insertions") kpiGainsNoIns.push(delta);
        if (mr[0].strategy === "ddb-heuristics-with-insertions") kpiGainsWithIns.push(delta);
      }}
      summaryRows.push({{
        app,
        mode: m,
        label: formatMode(m),
        strategy: mr[0].strategy,
        budget: mr[0].budget,
        style: st,
        stats,
        missing: missCount,
        delta,
        records: mr,
        totalLines: mr.find(r => r.numberOfLines)?.numberOfLines ?? null,
      }});
    }}
  }}

  // KPI cards
  const kpiEl = document.getElementById("kpis");
  const avg = arr => arr.length ? (arr.reduce((a, b) => a + b, 0) / arr.length) : null;
  const fmtGain = v => v === null ? "N/A" : `${{v >= 0 ? "+" : ""}}${{v.toFixed(meta.dec)}}${{meta.unit === "%" ? " pp" : ""}}`;
  const gNoIns = avg(kpiGainsNoIns);
  const gWithIns = avg(kpiGainsWithIns);
  kpiEl.innerHTML = `
    <div class="kpi"><div class="kpi-label">Filtered Runs</div><div class="kpi-value">${{records.length}}</div><div class="kpi-sub">${{appsPresent.length}} apps &bull; ${{missing.length}} missing</div></div>
    <div class="kpi"><div class="kpi-label">Avg Gain: No Insertions</div><div class="kpi-value" style="color:#2563eb">${{fmtGain(gNoIns)}}</div><div class="kpi-sub">Mean across ${{kpiGainsNoIns.length}} apps (budget=0.5)</div></div>
    <div class="kpi"><div class="kpi-label">Avg Gain: With Insertions</div><div class="kpi-value" style="color:#059669">${{fmtGain(gWithIns)}}</div><div class="kpi-sub">Mean across ${{kpiGainsWithIns.length}} apps (budget=0.5)</div></div>
    <div class="kpi"><div class="kpi-label">Active Metric</div><div class="kpi-value" style="font-size:17px;padding-top:4px">${{esc(meta.label)}}</div><div class="kpi-sub">Click app pills or dropdowns to slice</div></div>
  `;

  if (groupBy === "app-mode") {{
    for (const app of appsPresent) {{
      const rows = summaryRows.filter(r => r.app === app).map(r => ({{
        panelTitle: app,
        label: r.label,
        style: r.style,
        stats: r.stats,
        missing: r.missing,
        delta: r.delta,
        deltaUnit: meta.unit === "%" ? "pp" : "",
        isBaseline: r.strategy === "no-ddb-heuristics",
        points: r.records.map(rec => ({{ value: rec[metric], record: rec }})),
      }}));
      const vals = rows.flatMap(r => r.points.map(p => p.value));
      const bounds = scaleMode === "shared"
        ? globalBounds
        : niceTicks(Math.min(...vals), Math.max(...vals), meta.maxBound, false);
      const totalLines = summaryRows.find(r => r.app === app)?.totalLines;
      const totalValid = rows.reduce((acc, r) => acc + r.stats.n, 0);
      const totalMiss = rows.reduce((acc, r) => acc + r.missing, 0);

      const panel = document.createElement("article");
      panel.className = "panel";
      panel.innerHTML = `
        <div class="panel-header">
          <h2>${{esc(app)}}</h2>
          <span class="panel-meta">${{totalLines ? totalLines + " lines • " : ""}}${{totalValid}} runs${{totalMiss ? " • " + totalMiss + " missing" : ""}}</span>
        </div>
        ${{renderBoxplotSvg(rows, bounds, meta.unit, meta.dec, false)}}
      `;
      charts.appendChild(panel);
    }}
  }} else if (groupBy === "mode-app") {{
    const modesPresent = [...new Set(records.map(r => r.mode))].sort(modeSort);
    for (const mode of modesPresent) {{
      const rows = summaryRows.filter(r => r.mode === mode).map(r => ({{
        panelTitle: formatMode(mode),
        label: r.app,
        style: r.style,
        stats: r.stats,
        missing: r.missing,
        delta: r.delta,
        deltaUnit: meta.unit === "%" ? "pp" : "",
        isBaseline: r.strategy === "no-ddb-heuristics",
        points: r.records.map(rec => ({{ value: rec[metric], record: rec }})),
      }}));
      const vals = rows.flatMap(r => r.points.map(p => p.value));
      const bounds = scaleMode === "shared"
        ? globalBounds
        : niceTicks(Math.min(...vals), Math.max(...vals), meta.maxBound, false);
      const totalValid = rows.reduce((acc, r) => acc + r.stats.n, 0);
      const panel = document.createElement("article");
      panel.className = "panel";
      panel.innerHTML = `
        <div class="panel-header">
          <h2>${{esc(formatMode(mode))}}</h2>
          <span class="panel-meta">${{esc(mode)}} &bull; ${{totalValid}} runs</span>
        </div>
        ${{renderBoxplotSvg(rows, bounds, meta.unit, meta.dec, false)}}
      `;
      charts.appendChild(panel);
    }}
  }} else {{
    // Paired Delta vs cycle-matched baseline
    const baseLookup = new Map();
    for (const r of records) {{
      if (r.strategy === "no-ddb-heuristics" && r.cycle !== null) {{
        baseLookup.set(`${{r.app}}|${{r.cycle}}|${{r.budget}}`, r[metric]);
      }}
    }}
    const pairedGroups = new Map();
    for (const r of records) {{
      if (r.strategy === "no-ddb-heuristics" || r.cycle === null) continue;
      const baseVal = baseLookup.get(`${{r.app}}|${{r.cycle}}|${{r.budget}}`);
      if (baseVal === undefined) continue;
      const key = `${{r.app}}|${{r.mode}}`;
      if (!pairedGroups.has(key)) pairedGroups.set(key, {{ app: r.app, mode: r.mode, strategy: r.strategy, points: [] }});
      const diff = r[metric] - baseVal;
      pairedGroups.get(key).points.push({{
        value: diff,
        record: r,
        deltaInfo: `${{diff >= 0 ? "+" : ""}}${{diff.toFixed(meta.dec)}} (base ${{baseVal.toFixed(meta.dec)}})`,
      }});
    }}
    const ordered = [...pairedGroups.values()].sort((a, b) =>
      a.app !== b.app ? a.app.localeCompare(b.app) : modeSort(a.mode, b.mode)
    );
    if (!ordered.length) {{
      charts.innerHTML = `<div class="panel">No paired baseline cycles found for the selected filters.</div>`;
    }} else {{
      const allDiffs = ordered.flatMap(g => g.points.map(p => p.value));
      const bounds = niceTicks(Math.min(0, ...allDiffs), Math.max(0, ...allDiffs), null, true);
      const rows = ordered.map(g => ({{
        panelTitle: "Paired Δ vs Baseline",
        label: `${{g.app}} · ${{formatMode(g.mode)}}`,
        style: STRATEGIES[g.strategy] || {{ color: "#7c3aed", fill: "#c4b5fd" }},
        stats: summarize(g.points.map(p => p.value)),
        missing: 0,
        delta: null,
        isBaseline: false,
        points: g.points,
      }}));
      const panel = document.createElement("article");
      panel.className = "panel";
      panel.innerHTML = `
        <div class="panel-header">
          <h2>Paired Cycle Gain (&Delta; vs Matching No-DDB Baseline)</h2>
          <span class="panel-meta">${{ordered.length}} app/mode series &bull; dashed line = 0 (no change)</span>
        </div>
        ${{renderBoxplotSvg(rows, bounds, meta.unit === "%" ? "pp" : "", meta.dec, true, 295, 860)}}
      `;
      charts.appendChild(panel);
    }}
  }}

  // Bind hover tooltips
  document.querySelectorAll(".dot-hit").forEach(el => {{
    el.addEventListener("mousemove", evt => {{
      const payload = JSON.parse(decodeURIComponent(el.dataset.tip));
      const rowsHtml = payload.rows.map(([k, v]) => `<div class="tt-k">${{esc(k)}}</div><div class="tt-v">${{esc(v)}}</div>`).join("");
      showTooltip(evt, `<div class="tt-title">${{esc(payload.title)}}</div><div class="tt-grid">${{rowsHtml}}</div>`);
    }});
    el.addEventListener("mouseleave", hideTooltip);
  }});

  // Populate summary table
  const tbody = document.getElementById("summaryBody");
  tbody.innerHTML = summaryRows.map(r => {{
    const s = r.stats;
    const dStr = r.delta === null
      ? '<span style="color:#64748b">base</span>'
      : `<span class="${{r.delta >= 0 ? "pos" : "neg"}}">${{r.delta >= 0 ? "+" : ""}}${{r.delta.toFixed(meta.dec)}}${{meta.unit === "%" ? " pp" : ""}}</span>`;
    return `<tr>
      <td><strong>${{esc(r.app)}}</strong></td>
      <td><span class="swatch" style="width:9px;height:9px;background:${{r.style.fill}};border-color:${{r.style.color}};vertical-align:middle;margin-right:6px"></span>${{esc(r.mode)}}</td>
      <td class="num">${{s.n}}</td>
      <td class="num">${{r.missing || "&mdash;"}}</td>
      <td class="num"><strong>${{s.median.toFixed(meta.dec)}}${{meta.unit}}</strong></td>
      <td class="num">${{dStr}}</td>
      <td class="num">${{s.mean.toFixed(meta.dec)}} &plusmn; ${{s.sd.toFixed(meta.dec)}}</td>
      <td class="num">${{s.q1.toFixed(meta.dec)}}&ndash;${{s.q3.toFixed(meta.dec)}}</td>
      <td class="num">${{s.min.toFixed(meta.dec)}}&ndash;${{s.max.toFixed(meta.dec)}}</td>
    </tr>`;
  }}).join("");
}}

document.getElementById("downloadSvgBtn").addEventListener("click", () => {{
  const panels = [...document.querySelectorAll("#charts .panel")];
  if (!panels.length) return;
  const colW = Math.max(720, ...panels.map(p => Number(p.querySelector("svg").getAttribute("viewBox").split(/\\s+/)[2]) + 20));
  const gap = 20, pad = 20;
  const cols = panels.length === 1 ? 1 : 2;
  let y = 52;
  const blocks = [];
  for (let i = 0; i < panels.length; i += cols) {{
    const rowPanels = panels.slice(i, i + cols);
    let rowMaxH = 0;
    rowPanels.forEach((p, c) => {{
      const svg = p.querySelector("svg");
      const title = p.querySelector("h2")?.textContent || "";
      const meta = p.querySelector(".panel-meta")?.textContent || "";
      const vb = svg.getAttribute("viewBox").split(/\\s+/).map(Number);
      const h = vb[3] + 34;
      rowMaxH = Math.max(rowMaxH, h);
      const x = pad + c * (colW + gap);
      blocks.push(`<g transform="translate(${{x}}, ${{y}})">` +
        `<rect width="${{colW}}" height="${{h}}" rx="10" fill="#fff" stroke="#cbd5e1"/>` +
        `<text x="14" y="22" font-size="14" font-weight="700" fill="#0f172a">${{esc(title)}}</text>` +
        `<text x="${{colW - 14}}" y="22" text-anchor="end" font-size="11" fill="#64748b">${{esc(meta)}}</text>` +
        `<g transform="translate(10, 30)">${{svg.innerHTML}}</g></g>`);
    }});
    y += rowMaxH + gap;
  }}
  const totalW = pad * 2 + cols * colW + (cols - 1) * gap;
  const totalH = y + 10;
  const fullSvg = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${{totalW}} ${{totalH}}" width="${{totalW}}" height="${{totalH}}">` +
    `<style>text {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Arial, sans-serif; }}</style>` +
    `<rect width="${{totalW}}" height="${{totalH}}" fill="#f1f5f9"/>` +
    `<text x="${{pad}}" y="32" font-size="18" font-weight="700" fill="#0f172a">${{esc(document.getElementById("subtitle").textContent)}}</text>` +
    blocks.join("") + `</svg>`;
  const blob = new Blob([fullSvg], {{ type: "image/svg+xml;charset=utf-8" }});
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = "line-coverage-by-mode.svg";
  a.click();
  URL.revokeObjectURL(a.href);
}});

["groupBy", "budgetFilter", "metricSelect", "scaleSelect"].forEach(id =>
  document.getElementById(id).addEventListener("change", render)
);
render();
</script>
</body>
</html>
"""


def parse_args(argv=None):
    """Parse CLI arguments."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=DEFAULT_INPUT,
                        help="path to comparison-summary.csv (default: results/comparison-summary.csv)")
    parser.add_argument("--output", type=Path,
                        help="output file path (default: results/line-coverage-by-mode.{html,svg})")
    parser.add_argument("--format", choices=("html", "svg", "both"), default=None,
                        help="output format (default: both when --output is omitted)")
    parser.add_argument("--app", nargs="+",
                        help="filter to one or more application names")
    parser.add_argument("--budget", choices=("all", "0.5", "default", "standard"), default="all",
                        help="filter by phase-budget suffix (default: all)")
    parser.add_argument("--shared-scale", action="store_true",
                        help="use one shared X-axis scale across all panels in the static SVG")
    parser.add_argument("--no-open", action="store_true",
                        help="do not automatically open the generated HTML file in Chrome")
    parser.add_argument("--chrome-path", type=Path,
                        help="explicit path to the Chrome executable")
    return parser.parse_args(argv)


def find_chrome(explicit_path=None):
    """Locate the Google Chrome executable if installed."""
    if explicit_path is not None:
        return explicit_path if explicit_path.is_file() else None
    for name in ("google-chrome", "chrome", "chromium", "chromium-browser"):
        found = shutil.which(name)
        if found:
            return Path(found)
    candidates = []
    if os.name == "nt":
        for env_var in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            base = os.environ.get(env_var)
            if base:
                candidates.append(Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe")
    elif sys.platform == "darwin":
        candidates.append(Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"))
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def open_in_chrome(target_path, chrome_path=None):
    """Open the generated HTML file in Google Chrome without blocking exit."""
    url = target_path.resolve().as_uri()
    chrome = find_chrome(chrome_path)
    if chrome is not None:
        try:
            subprocess.Popen([str(chrome), url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            print(f"Opened {url} in Chrome ({chrome})")
            return True
        except OSError as error:
            print(f"Warning: failed to launch Chrome ({chrome}): {error}", file=sys.stderr)
    elif chrome_path is not None:
        print(f"Warning: Chrome executable not found at {chrome_path}; trying default browser", file=sys.stderr)
    if webbrowser.open(url):
        print(f"Opened {url} in default browser")
        return True
    print(f"Warning: could not open browser automatically for {url}", file=sys.stderr)
    return False


def resolve_outputs(args):
    """Determine which output paths and formats to write."""
    input_dir = args.input.resolve().parent
    fmt = args.format
    if args.output is not None:
        out = args.output.resolve()
        if fmt is None:
            fmt = "svg" if out.suffix.lower() == ".svg" else "html"
        if fmt == "both":
            return out.with_suffix(".html"), out.with_suffix(".svg")
        if fmt == "svg":
            return None, out
        return out, None

    if fmt is None:
        fmt = "both"
    html_path = input_dir / "line-coverage-by-mode.html" if fmt in ("html", "both") else None
    svg_path = input_dir / "line-coverage-by-mode.svg" if fmt in ("svg", "both") else None
    return html_path, svg_path


def main(argv=None):
    """Generate SVG and/or HTML graphs from comparison-summary.csv."""
    args = parse_args(argv)
    input_path = args.input.resolve()
    records, missing_records = load_summary_csv(input_path, app_filter=args.app, budget_filter=args.budget)
    groups = build_app_groups(records, missing_records)
    html_path, svg_path = resolve_outputs(args)

    if svg_path is not None:
        svg_path.parent.mkdir(parents=True, exist_ok=True)
        svg_path.write_text(render_standalone_svg(groups, input_path.name, shared_scale=args.shared_scale), encoding="utf-8")
        print(f"Wrote SVG graph to {svg_path}")

    if html_path is not None:
        html_path.parent.mkdir(parents=True, exist_ok=True)
        html_path.write_text(render_interactive_html(records, missing_records, input_path.name), encoding="utf-8")
        print(f"Wrote interactive HTML graph to {html_path}")
        no_open_env = os.environ.get("EMB_NO_OPEN_BROWSER", "").strip().lower() in ("1", "true", "yes")
        if not args.no_open and not no_open_env:
            open_in_chrome(html_path, args.chrome_path)


if __name__ == "__main__":
    main()
