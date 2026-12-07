"""Integration checks for white-box comparison metric extraction."""

import csv
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).with_name("summarize-wb-comparison.py")
MODES = ("no-ddb-heuristics",
         "ddb-heuristics-no-insertions",
         "ddb-heuristics-with-insertions")


class SummarizeWbComparisonTest(unittest.TestCase):
    """Verify summary rows and LaTeX tables from real files on disk."""

    def test_all_cycle_modes_become_rows_with_coverage_and_ddb_metrics(self):
        """World Cup comparison cycles retain separate metrics and produce both .tex tables."""
        with tempfile.TemporaryDirectory() as temporary:
            results = Path(temporary) / "results"
            for cycle in (1, 2):
                for mode in MODES:
                    folder = results / "world-cup" / f"cycle-{cycle:03d}" / mode
                    folder.mkdir(parents=True)
                    (folder / "run.json").write_text(json.dumps({
                        "seed": 26, "evomaster_exit_code": 0,
                        "warnings": ["check coverage"] if cycle == 2 and mode == MODES[-1] else [],
                    }), encoding="utf-8")
                    if cycle == 2 and mode == MODES[-1]:
                        continue  # A failed run still needs a summary row.
                    fields = ("seed", "generatedTests", "evaluatedTests", "coveredTargets",
                              "coveredLines", "numberOfLines", "coveredBranches",
                              "numberOfBranches", "covered2xx", "distinct500Faults",
                              "potentialFaults", "dynamoDbHeuristicsEvaluationCount",
                              "dynamoDbInsertedRecords")
                    with (folder / "statistics.csv").open("w", newline="", encoding="utf-8") as target:
                        writer = csv.DictWriter(target, fieldnames=fields)
                        writer.writeheader()
                        if cycle == 1 and mode == MODES[0]:
                            writer.writerow({"generatedTests": 1, "coveredLines": 1})
                        writer.writerow({
                            "seed": 26, "generatedTests": 11, "evaluatedTests": 55,
                            "coveredTargets": 90,
                            "coveredLines": 30 if mode == "ddb-heuristics-with-insertions" else 25,
                            "numberOfLines": 40,
                            "coveredBranches": 8, "numberOfBranches": 20,
                            "covered2xx": 9 if mode == "ddb-heuristics-with-insertions" else 6,
                            "distinct500Faults": 4 if mode == "ddb-heuristics-with-insertions" else 2,
                            "potentialFaults": 12 if mode == "ddb-heuristics-with-insertions" else 7,
                            "dynamoDbHeuristicsEvaluationCount": 7 if mode != "no-ddb-heuristics" else 0,
                            "dynamoDbInsertedRecords": 3 if mode == "ddb-heuristics-with-insertions" else 0,
                        })
            legacy = results / "world-cup" / "run-001"
            legacy.mkdir()
            (legacy / "statistics.csv").write_text("generatedTests\n999\n", encoding="utf-8")
            legacy_budget = results / "world-cup" / "cycle-001" / "no-ddb-heuristics-extra-phase-budget-0.5"
            legacy_budget.mkdir(parents=True)
            (legacy_budget / "statistics.csv").write_text("coveredLines,numberOfLines\n999,1000\n", encoding="utf-8")

            env = {**os.environ, "EMB_NO_OPEN_BROWSER": "1"}
            completed = subprocess.run([sys.executable, str(SCRIPT), "--results-dir", str(results)],
                                       capture_output=True, text=True, env=env)
            self.assertEqual(0, completed.returncode, completed.stdout + completed.stderr)
            self.assertIn("6 rows", completed.stdout)
            output = results / "comparison-summary.csv"
            tex_output = results / "comparison-summary.tex"
            faults_tex_output = results / "comparison-summary-faults-2xx.tex"
            self.assertTrue(tex_output.is_file())
            self.assertTrue(faults_tex_output.is_file())
            with output.open(newline="", encoding="utf-8") as source:
                rows = list(csv.DictReader(source))
            self.assertEqual(6, len(rows))
            self.assertEqual([(str(cycle), mode) for cycle in (1, 2) for mode in MODES],
                             [(row["cycle"], row["mode"]) for row in rows])
            self.assertEqual("11", rows[0]["generatedTests"])
            self.assertEqual("55", rows[0]["evaluatedTests"])
            self.assertEqual("62.50", rows[0]["lineCoveragePct"])
            self.assertEqual("40.00", rows[0]["branchCoveragePct"])
            self.assertEqual("7", rows[1]["dynamoDbHeuristicsEvaluationCount"])
            self.assertEqual("3", rows[2]["dynamoDbInsertedRecords"])
            self.assertEqual("missing", rows[-1]["statistics_status"])
            self.assertEqual("", rows[-1]["generatedTests"])
            self.assertEqual("check coverage", rows[-1]["warnings"])
            self.assertIn("missing or empty statistics", completed.stderr)
            self.assertTrue((results / "line-coverage-by-mode.html").is_file())
            self.assertTrue((results / "line-coverage-by-mode.svg").is_file())

            tex = tex_output.read_text(encoding="utf-8")
            self.assertIn(r"\begin{tabular}{lr}", tex)
            self.assertIn(r" & world-cup \\", tex)
            self.assertIn(r"Base & 25,0 \\", tex)
            self.assertIn(r"H & 25,0 \\", tex)
            self.assertIn(r"G+H & 30,0 \\", tex)
            self.assertIn(r"$p_{\mathrm{H,Base}}$ & 1,00 \\", tex)
            self.assertIn(r"$p_{\mathrm{G+H,Base}}$", tex)
            self.assertIn(r"$p_{\mathrm{G+H,H}}$", tex)
            self.assertIn(r"$\hat A_{\mathrm{H,Base}}$ & 0,50 \\", tex)
            self.assertIn(r"$\hat A_{\mathrm{G+H,Base}}$ & 1,00 \\", tex)

            faults_tex = faults_tex_output.read_text(encoding="utf-8")
            self.assertIn(r"\multicolumn{2}{l}{\textbf{Distinct 500 Faults}} \\", faults_tex)
            self.assertIn(r"\multicolumn{2}{l}{\textbf{Potential Faults}} \\", faults_tex)
            self.assertIn(r"\multicolumn{2}{l}{\textbf{Covered 2xx}} \\", faults_tex)
            self.assertIn(r"Base & 2,0 \\", faults_tex)
            self.assertIn(r"G+H & 4,0 \\", faults_tex)
            self.assertIn(r"Base & 7,0 \\", faults_tex)
            self.assertIn(r"G+H & 12,0 \\", faults_tex)
            self.assertIn(r"Base & 6,0 \\", faults_tex)
            self.assertIn(r"G+H & 9,0 \\", faults_tex)

    def test_latex_mann_whitney_a12_and_comma_formatting(self):
        """Multi-app LaTeX table computes SciPy Mann-Whitney p-values, A12, and handles all-tied samples."""
        spec = importlib.util.spec_from_file_location("summarize_wb", SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        p_val, a12 = mod.mann_whitney_a12([4, 5, 6], [1, 2, 3])
        self.assertAlmostEqual(0.10, p_val, places=6)
        self.assertAlmostEqual(1.0, a12, places=6)

        tied_p, tied_a12 = mod.mann_whitney_a12([359] * 10, [359] * 10)
        self.assertEqual(1.0, tied_p)
        self.assertEqual(0.5, tied_a12)

        rows = []
        for idx in range(1, 6):
            rows.extend([
                {"app": "api-one", "mode": "no-ddb-heuristics", "coveredLines": str(10 + idx)},
                {"app": "api-one", "mode": "ddb-heuristics-no-insertions", "coveredLines": str(10 + idx)},
                {"app": "api-one", "mode": "ddb-heuristics-with-insertions", "coveredLines": str(100 + idx)},
                {"app": "api-two", "mode": "no-ddb-heuristics", "coveredLines": str(200 + idx)},
            ])
        tex = mod.render_latex_table(rows)
        self.assertIn(r"\begin{tabular}{lrr}", tex)
        self.assertIn(r" & api-one & api-two \\", tex)
        self.assertIn(r"Base & 13,0 & 203,0 \\", tex)
        self.assertIn(r"H & 13,0 & -- \\", tex)
        self.assertIn(r"G+H & 103,0 & -- \\", tex)
        self.assertIn(r"$p_{\mathrm{H,Base}}$ & 1,00 & -- \\", tex)
        self.assertIn(r"$p_{\mathrm{G+H,Base}}$ & 0,008 & -- \\", tex)
        self.assertIn(r"$\hat A_{\mathrm{G+H,Base}}$ & 1,00 & -- \\", tex)

    def test_kruskal_wallis_compares_independent_mode_samples(self):
        """World Cup coverage samples use a global test without cycle matching."""
        spec = importlib.util.spec_from_file_location("summarize_wb", SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        values = {
            ("world-cup", "Base"): [50, 10, 40, 20, 30],
            ("world-cup", "H"): [100, 60, 90, 70, 80],
            ("world-cup", "G+H"): [150, 110, 140, 120, 130],
        }
        self.assertAlmostEqual(0.0019304541362277093,
                               mod.kruskal_wallis_p_value(values, "world-cup"))
        self.assertAlmostEqual(mod.kruskal_wallis_p_value(values, "world-cup"),
                               mod.kruskal_wallis_p_value({
                                   **values, ("world-cup", "H"): list(reversed(values[("world-cup", "H")]))
                               }, "world-cup"))
        self.assertIsNone(mod.kruskal_wallis_p_value({
            **values, ("world-cup", "H"): [15, 25, 35, 45]
        }, "world-cup"))
        self.assertIsNone(mod.kruskal_wallis_p_value({
            **values, ("world-cup", "H"): [15, 25, 35, 45, float("nan")]
        }, "world-cup"))
        self.assertEqual(1.0, mod.kruskal_wallis_p_value({
            ("world-cup", label): [10] * 5 for label in ("Base", "H", "G+H")
        }, "world-cup"))

        rows = [{"app": "world-cup", "mode": mode, "coveredLines": str(value)}
                for mode, samples in (("no-ddb-heuristics", [50, 10, 40, 20, 30]),
                                      ("ddb-heuristics-no-insertions", [100, 60, 90, 70, 80]),
                                      ("ddb-heuristics-with-insertions", [150, 110, 140, 120, 130]))
                for value in samples]
        tex = mod.render_latex_table(rows)
        self.assertIn(r"$p_{\mathrm{Kruskal-Wallis}}$ & 0,002 \\", tex)
        self.assertIn("independent runs across all three modes", tex)

    def test_faults_and_2xx_stacked_latex_table_and_custom_output_path(self):
        """Stacked faults/2xx table computes per-section means, p-values, and A12 across World Cup APIs."""
        spec = importlib.util.spec_from_file_location("summarize_wb", SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        rows = []
        for idx in range(1, 6):
            rows.extend([
                {
                    "app": "argentina-api", "mode": "no-ddb-heuristics",
                    "distinct500Faults": str(2 + idx), "potentialFaults": str(10 + idx), "covered2xx": "5",
                },
                {
                    "app": "argentina-api", "mode": "ddb-heuristics-no-insertions",
                    "distinct500Faults": str(2 + idx), "potentialFaults": str(10 + idx), "covered2xx": "5",
                },
                {
                    "app": "argentina-api", "mode": "ddb-heuristics-with-insertions",
                    "distinct500Faults": str(12 + idx), "potentialFaults": str(30 + idx), "covered2xx": "9",
                },
                {
                    "app": "brazil-api", "mode": "no-ddb-heuristics",
                    "distinct500Faults": "4", "potentialFaults": "20", "covered2xx": "8",
                },
            ])

        tex = mod.render_faults_2xx_latex_table(rows)
        self.assertEqual(1, tex.count(r"\begin{table}[htbp]"))
        self.assertIn(r"\begin{tabular}{lrr}", tex)
        self.assertIn(r" & argentina-api & brazil-api \\", tex)
        self.assertIn(r"\multicolumn{3}{l}{\textbf{Distinct 500 Faults}} \\", tex)
        self.assertIn(r"\multicolumn{3}{l}{\textbf{Potential Faults}} \\", tex)
        self.assertIn(r"\multicolumn{3}{l}{\textbf{Covered 2xx}} \\", tex)
        self.assertIn(r"Base & 5,0 & 4,0 \\", tex)
        self.assertIn(r"G+H & 15,0 & -- \\", tex)
        self.assertIn(r"Base & 13,0 & 20,0 \\", tex)
        self.assertIn(r"G+H & 33,0 & -- \\", tex)
        self.assertIn(r"Base & 5,0 & 8,0 \\", tex)
        self.assertIn(r"G+H & 9,0 & -- \\", tex)
        self.assertIn(r"$p_{\mathrm{H,Base}}$ & 1,00 & -- \\", tex)
        self.assertIn(r"$p_{\mathrm{G+H,Base}}$ & 0,008 & -- \\", tex)
        self.assertIn(r"$\hat A_{\mathrm{G+H,Base}}$ & 1,00 & -- \\", tex)
        self.assertNotIn("nan", tex.lower())

        with tempfile.TemporaryDirectory() as temporary:
            results = Path(temporary) / "results"
            folder = results / "uruguay-api" / "cycle-001" / MODES[0]
            folder.mkdir(parents=True)
            with (folder / "statistics.csv").open("w", newline="", encoding="utf-8") as target:
                writer = csv.DictWriter(
                    target,
                    fieldnames=("seed", "coveredLines", "numberOfLines",
                                "distinct500Faults", "potentialFaults", "covered2xx"),
                )
                writer.writeheader()
                writer.writerow({
                    "seed": 30, "coveredLines": 50, "numberOfLines": 100,
                    "distinct500Faults": 3, "potentialFaults": 11, "covered2xx": 7,
                })
            custom_faults = Path(temporary) / "tables" / "faults.tex"
            completed = subprocess.run(
                [sys.executable, str(SCRIPT), "--results-dir", str(results),
                 "--faults-tex-output", str(custom_faults), "--no-plot"],
                capture_output=True, text=True,
            )
            self.assertEqual(0, completed.returncode, completed.stdout + completed.stderr)
            self.assertTrue(custom_faults.is_file())
            self.assertFalse((results / "comparison-summary-faults-2xx.tex").exists())
            custom_tex = custom_faults.read_text(encoding="utf-8")
            self.assertIn(r"Base & 3,0 \\", custom_tex)
            self.assertIn(r"Base & 11,0 \\", custom_tex)
            self.assertIn(r"Base & 7,0 \\", custom_tex)

    def test_empty_results_do_not_create_a_summary(self):
        """An empty FIFA tournament directory reports that no cycles were found."""
        with tempfile.TemporaryDirectory() as temporary:
            results = Path(temporary)
            completed = subprocess.run([sys.executable, str(SCRIPT), "--results-dir", str(results)],
                                       capture_output=True, text=True)
            self.assertNotEqual(0, completed.returncode)
            self.assertIn("no cycle/mode runs found", completed.stderr)
            self.assertFalse((results / "comparison-summary.csv").exists())
            self.assertFalse((results / "comparison-summary.tex").exists())
            self.assertFalse((results / "comparison-summary-faults-2xx.tex").exists())

    def test_all_missing_statistics_skips_plotting_without_failing(self):
        """Missing-only runs still write the summary CSV and LaTeX tables before skipping plots."""
        with tempfile.TemporaryDirectory() as temporary:
            results = Path(temporary) / "results"
            folder = results / "world-cup" / "cycle-001" / MODES[0]
            folder.mkdir(parents=True)
            (folder / "run.json").write_text(json.dumps({"seed": 7}), encoding="utf-8")

            completed = subprocess.run([sys.executable, str(SCRIPT), "--results-dir", str(results)],
                                       capture_output=True, text=True)
            self.assertEqual(0, completed.returncode, completed.stdout + completed.stderr)
            self.assertTrue((results / "comparison-summary.csv").is_file())
            self.assertTrue((results / "comparison-summary.tex").is_file())
            self.assertTrue((results / "comparison-summary-faults-2xx.tex").is_file())
            self.assertIn("no valid lineCoveragePct rows to plot", completed.stderr)
            self.assertFalse((results / "line-coverage-by-mode.html").exists())

    def test_no_plot_flag_skips_graph_generation(self):
        """Passing --no-plot writes only the summary CSV and LaTeX tables."""
        with tempfile.TemporaryDirectory() as temporary:
            results = Path(temporary) / "results"
            folder = results / "world-cup" / "cycle-001" / MODES[0]
            folder.mkdir(parents=True)
            with (folder / "statistics.csv").open("w", newline="", encoding="utf-8") as target:
                writer = csv.DictWriter(target, fieldnames=("seed", "coveredLines", "numberOfLines"))
                writer.writeheader()
                writer.writerow({"seed": 7, "coveredLines": 10, "numberOfLines": 20})

            completed = subprocess.run(
                [sys.executable, str(SCRIPT), "--results-dir", str(results), "--no-plot"],
                capture_output=True, text=True,
            )
            self.assertEqual(0, completed.returncode, completed.stdout + completed.stderr)
            self.assertTrue((results / "comparison-summary.csv").is_file())
            self.assertTrue((results / "comparison-summary.tex").is_file())
            self.assertTrue((results / "comparison-summary-faults-2xx.tex").is_file())
            self.assertFalse((results / "line-coverage-by-mode.html").exists())
            self.assertFalse((results / "line-coverage-by-mode.svg").exists())


if __name__ == "__main__":
    unittest.main()
