#!/usr/bin/env python3
"""Summarize white-box comparison cycles into CSV and LaTeX summary tables.

Example:
    python scripts/summarize-wb-comparison.py --results-dir results \
        --output results/comparison-summary.csv
"""

import argparse
import csv
import json
import math
import re
import subprocess
import sys
from pathlib import Path

from scipy.stats import kruskal, mannwhitneyu


PROJECT_DIR = Path(__file__).resolve().parent.parent
PLOT_SCRIPT = Path(__file__).with_name("plot-wb-comparison.py")
CYCLE_NAME = re.compile(r"cycle-(\d+)$", re.IGNORECASE)
MODE_ORDER = {
    "no-ddb-heuristics": 0,
    "ddb-heuristics-no-insertions": 1,
    "ddb-heuristics-with-insertions": 2,
}
TEX_MODE_GROUPS = (
    ("Base", "no-ddb-heuristics"),
    ("H", "ddb-heuristics-no-insertions"),
    ("G+H", "ddb-heuristics-with-insertions"),
)
TEX_COMPARISONS = (
    ("H", "Base"),
    ("G+H", "Base"),
    ("G+H", "H"),
)
FAULTS_AND_2XX_SECTIONS = (
    ("distinct500Faults", "Distinct 500 Faults"),
    ("potentialFaults", "Potential Faults"),
    ("covered2xx", "Covered 2xx"),
)
METRICS = (
    "generatedTests", "generatedTestTotalSize", "evaluatedTests", "evaluatedActions",
    "coveredTargets", "coveredLines", "numberOfLines", "lineCoveragePct",
    "coveredBranches", "numberOfBranches", "branchCoveragePct",
    "bootTimeCoveredTargets", "searchTimeCoveredTargets", "covered2xx",
    "distinct500Faults", "potentialFaults", "coverageFailures", "testTimeouts",
)
BASE_COLUMNS = ("app", "cycle", "mode", "seed", "evomaster_exit_code",
                "error", "warnings", "statistics_status", *METRICS)


def percentage(covered, total):
    """Return a percentage when both coverage counts are available."""
    try:
        denominator = int(total)
        return f"{100 * int(covered) / denominator:.2f}" if denominator else ""
    except (TypeError, ValueError):
        return ""


def read_statistics(path):
    """Read the last statistics row, since EvoMaster can append snapshots."""
    if not path.is_file():
        return {}, "missing"
    with path.open(newline="", encoding="utf-8-sig") as source:
        rows = list(csv.DictReader(source))
    if not rows:
        return {}, "empty"
    return rows[-1], "ok"


def read_metadata(path):
    """Read run metadata when present; older results may only have statistics."""
    if not path.is_file():
        return {}
    with path.open(encoding="utf-8") as source:
        return json.load(source)


def run_directories(results_dir):
    """Find standard mode folders in every application's numbered comparison cycles."""
    discovered = []
    for app_dir in results_dir.iterdir():
        if not app_dir.is_dir():
            continue
        for cycle_dir in app_dir.iterdir():
            match = CYCLE_NAME.fullmatch(cycle_dir.name)
            if not cycle_dir.is_dir() or match is None:
                continue
            for mode_dir in cycle_dir.iterdir():
                if (mode_dir.is_dir() and mode_dir.name in MODE_ORDER
                        and any((mode_dir / name).is_file() for name in
                                ("run.json", "statistics.csv", "controller.log", "evomaster.log"))):
                    discovered.append((app_dir.name, int(match.group(1)), mode_dir))
    return sorted(discovered, key=lambda item: (item[0].lower(), item[1],
                                                MODE_ORDER.get(item[2].name, len(MODE_ORDER)),
                                                item[2].name.lower()))


def summarize(results_dir):
    """Build summary rows and collect every DynamoDB column in the raw statistics."""
    rows = []
    ddb_columns = set()
    for app, cycle, mode_dir in run_directories(results_dir):
        stats, status = read_statistics(mode_dir / "statistics.csv")
        metadata = read_metadata(mode_dir / "run.json")
        row = {"app": app, "cycle": cycle, "mode": mode_dir.name,
               "seed": metadata.get("seed", stats.get("seed", "")),
               "evomaster_exit_code": metadata.get("evomaster_exit_code", ""),
               "error": metadata.get("error") or "",
               "warnings": "; ".join(metadata.get("warnings") or []),
               "statistics_status": status}
        for metric in METRICS:
            row[metric] = stats.get(metric, "")
        row["lineCoveragePct"] = percentage(stats.get("coveredLines"), stats.get("numberOfLines"))
        row["branchCoveragePct"] = percentage(stats.get("coveredBranches"),
                                              stats.get("numberOfBranches"))
        for name, value in stats.items():
            if "dynamo" in name.lower() or "ddb" in name.lower():
                ddb_columns.add(name)
                row[name] = value
        rows.append(row)
    return rows, sorted(ddb_columns, key=str.lower)


def mann_whitney_a12(sample_a, sample_b):
    """Return two-sided Mann-Whitney U p-value (via SciPy) and Vargha-Delaney A12(A, B)."""
    n1 = len(sample_a)
    n2 = len(sample_b)
    if n1 == 0 or n2 == 0:
        return None, None
    # When every value across both samples is identical, Var(U) == 0 and SciPy's asymptotic
    # approximation returns NaN; stochastic equivalence gives A12 = 0.5 and p = 1.0.
    if len(set(sample_a).union(sample_b)) == 1:
        return 1.0, 0.5
    result = mannwhitneyu(sample_a, sample_b, alternative="two-sided", method="auto")
    u_stat = float(result.statistic)
    p_value = float(result.pvalue)
    a12 = u_stat / (n1 * n2)
    if math.isnan(p_value):
        p_value = 1.0
    return p_value, a12


def kruskal_wallis_p_value(by_app_mode, app):
    """Compare independent mode samples with the global Kruskal-Wallis test."""
    samples = [by_app_mode.get((app, label), []) for label, _ in TEX_MODE_GROUPS]
    if any(len(sample) < 5 for sample in samples):
        return None
    if any(not math.isfinite(value) for sample in samples for value in sample):
        return None
    if len(set().union(*samples)) == 1:
        return 1.0
    p_value = float(kruskal(*samples).pvalue)
    return None if math.isnan(p_value) else p_value


def _tex_escape(text):
    """Escape common LaTeX special characters in application header names."""
    return (text.replace("\\", "\\textbackslash{}")
                .replace("_", "\\_")
                .replace("&", "\\&")
                .replace("%", "\\%")
                .replace("#", "\\#"))


def _format_comma_decimal(value, decimals):
    return f"{value:.{decimals}f}".replace(".", ",")


def _format_p_value(p_value):
    if p_value is None:
        return "--"
    if p_value < 0.001:
        return "$< 0{,}001$"
    if p_value < 0.1:
        return _format_comma_decimal(p_value, 3)
    return _format_comma_decimal(p_value, 2)


def _format_a12(a12):
    if a12 is None:
        return "--"
    return _format_comma_decimal(a12, 2)


def _mode_bucket(mode_name):
    """Map an exact standard mode name to its LaTeX group label."""
    for label, expected in TEX_MODE_GROUPS:
        if mode_name == expected:
            return label
    return None


def _collect_apps(rows):
    """Return unique application names in deterministic first-seen order."""
    apps = []
    seen = set()
    for row in rows:
        app = row["app"]
        if app not in seen:
            seen.add(app)
            apps.append(app)
    return apps


def _group_metric_values(rows, metric):
    """Group numeric values of a metric by (app, mode_label)."""
    by_app_mode = {}
    for row in rows:
        bucket = _mode_bucket(row["mode"])
        if bucket is None:
            continue
        raw = row.get(metric, "")
        if raw in ("", None):
            continue
        try:
            val = float(raw)
        except (TypeError, ValueError):
            continue
        by_app_mode.setdefault((row["app"], bucket), []).append(val)
    return by_app_mode


def _render_metric_section_lines(apps, rows, metric, section_title=None):
    """Render means, Kruskal-Wallis, Mann-Whitney, and A12 for one metric."""
    by_app_mode = _group_metric_values(rows, metric)
    lines = []
    if section_title is not None:
        span = len(apps) + 1
        lines.append(rf"\multicolumn{{{span}}}{{l}}{{\textbf{{{_tex_escape(section_title)}}}}} \\")
        lines.append(r"\hline")

    for label, _ in TEX_MODE_GROUPS:
        cells = []
        for app in apps:
            vals = by_app_mode.get((app, label), [])
            cells.append(_format_comma_decimal(sum(vals) / len(vals), 1) if vals else "--")
        lines.append(rf"{label} & {' & '.join(cells)} \\")

    lines.append(r"\hline")

    kruskal_cells = [_format_p_value(kruskal_wallis_p_value(by_app_mode, app))
                     for app in apps]
    lines.append(rf"$p_{{\mathrm{{Kruskal-Wallis}}}}$ & {' & '.join(kruskal_cells)} \\")

    stats_cache = {}
    for a_label, b_label in TEX_COMPARISONS:
        p_cells = []
        for app in apps:
            p_val, a12 = mann_whitney_a12(
                by_app_mode.get((app, a_label), []),
                by_app_mode.get((app, b_label), []),
            )
            stats_cache[(app, a_label, b_label)] = (p_val, a12)
            p_cells.append(_format_p_value(p_val))
        lines.append(rf"$p_{{\mathrm{{{a_label},{b_label}}}}}$ & {' & '.join(p_cells)} \\")

    lines.append(r"\hline")

    for a_label, b_label in TEX_COMPARISONS:
        a_cells = [_format_a12(stats_cache[(app, a_label, b_label)][1]) for app in apps]
        lines.append(rf"$\hat A_{{\mathrm{{{a_label},{b_label}}}}}$ & {' & '.join(a_cells)} \\")

    lines.append(r"\hline")
    return lines


def render_multi_metric_latex_table(rows, metric_sections):
    """Build a LaTeX table with means and statistical comparisons for each metric."""
    apps = _collect_apps(rows)
    col_spec = "l" + ("r" * len(apps))
    header_cols = " & ".join(_tex_escape(app) for app in apps)
    lines = [
        r"\begin{table}[htbp]",
        r"\centering",
        r"\small",
        r"\setlength{\tabcolsep}{9pt}",
        rf"\begin{{tabular}}{{{col_spec}}}",
        r"\hline",
        rf" & {header_cols} \\",
        r"\hline",
    ]
    for metric, section_title in metric_sections:
        lines.extend(_render_metric_section_lines(apps, rows, metric, section_title=section_title))
    lines.extend([
        r"\end{tabular}",
        r"\par\smallskip{\footnotesize Kruskal-Wallis compares the independent runs across all three modes.}",
        r"\end{table}",
        "",
    ])
    return "\n".join(lines)


def render_latex_table(rows, metric="coveredLines"):
    """Build a LaTeX table summarizing means, Kruskal-Wallis p, Mann-Whitney p, and A12."""
    return render_multi_metric_latex_table(rows, ((metric, None),))


def render_faults_2xx_latex_table(rows):
    """Build a stacked LaTeX table for distinct 500 faults, potential faults, and covered 2xx."""
    return render_multi_metric_latex_table(rows, FAULTS_AND_2XX_SECTIONS)


def main():
    """Write deterministic CSV and LaTeX summaries without changing raw run files."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results-dir", type=Path, default=PROJECT_DIR / "results",
                        help="root containing application/cycle/mode folders")
    parser.add_argument("--output", type=Path,
                        help="summary CSV path (default: <results-dir>/comparison-summary.csv)")
    parser.add_argument("--tex-output", type=Path,
                        help="summary LaTeX path (default: same path as --output with .tex suffix)")
    parser.add_argument("--faults-tex-output", type=Path,
                        help="faults and 2xx LaTeX path (default: <tex-output-stem>-faults-2xx.tex)")
    parser.add_argument("--tex-metric", default="coveredLines",
                        help="numeric metric column summarized in the primary LaTeX table (default: coveredLines)")
    parser.add_argument("--no-plot", action="store_true",
                        help="skip running plot-wb-comparison.py after writing the CSV")
    args = parser.parse_args()
    results_dir = args.results_dir.resolve()
    if not results_dir.is_dir():
        parser.error(f"results directory does not exist: {results_dir}")
    rows, ddb_columns = summarize(results_dir)
    if not rows:
        parser.error(f"no cycle/mode runs found in {results_dir}")
    output = (args.output or results_dir / "comparison-summary.csv").resolve()
    tex_output = (args.tex_output or output.with_suffix(".tex")).resolve()
    faults_tex_output = (
        args.faults_tex_output or tex_output.with_name(f"{tex_output.stem}-faults-2xx.tex")
    ).resolve()
    raw_files = [mode_dir / name for _, _, mode_dir in run_directories(results_dir)
                 for name in ("run.json", "statistics.csv", "controller.log", "evomaster.log")]
    if output in raw_files or tex_output in raw_files or faults_tex_output in raw_files:
        parser.error("output path points to a raw run file")
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("w", newline="", encoding="utf-8") as target:
        writer = csv.DictWriter(target, fieldnames=[*BASE_COLUMNS, *ddb_columns])
        writer.writeheader()
        writer.writerows(rows)
    tex_output.parent.mkdir(parents=True, exist_ok=True)
    tex_output.write_text(render_latex_table(rows, metric=args.tex_metric), encoding="utf-8")
    faults_tex_output.parent.mkdir(parents=True, exist_ok=True)
    faults_tex_output.write_text(render_faults_2xx_latex_table(rows), encoding="utf-8")
    missing = sum(row["statistics_status"] != "ok" for row in rows)
    print(f"Wrote {len(rows)} rows to {output}")
    print(f"Wrote LaTeX table to {tex_output}")
    print(f"Wrote faults/2xx LaTeX table to {faults_tex_output}")
    if missing:
        print(f"Warning: {missing} run(s) have missing or empty statistics", file=sys.stderr)
    if not args.no_plot:
        if not PLOT_SCRIPT.is_file():
            print(f"Warning: plot script not found at {PLOT_SCRIPT}; skipping graphs", file=sys.stderr)
        elif not any(row["lineCoveragePct"] for row in rows):
            print("Warning: no valid lineCoveragePct rows to plot; skipping graphs", file=sys.stderr)
        else:
            subprocess.run([sys.executable, str(PLOT_SCRIPT), "--input", str(output)], check=True)


if __name__ == "__main__":
    main()
