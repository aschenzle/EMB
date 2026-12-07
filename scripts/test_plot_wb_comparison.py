"""Tests for SVG and interactive HTML line-coverage plotting from comparison-summary.csv."""

import csv
import importlib.util
import json
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import xml.etree.ElementTree as ET
from pathlib import Path


SCRIPT = Path(__file__).with_name("plot-wb-comparison.py")


class PlotWbComparisonTest(unittest.TestCase):
    """Verify grouping, filtering, SVG validity, and HTML embedding."""

    def _write_sample_csv(self, path):
        fields = (
            "app", "cycle", "mode", "seed", "evomaster_exit_code", "error", "warnings",
            "statistics_status", "generatedTests", "evaluatedTests", "coveredLines",
            "numberOfLines", "lineCoveragePct", "coveredBranches", "numberOfBranches",
            "branchCoveragePct", "covered2xx", "distinct500Faults", "potentialFaults",
            "dynamoDbHeuristicsEvaluationCount", "dynamoDbInsertedRecords",
        )
        rows = [
            ("alpha-app", 1, "no-ddb-heuristics-extra-phase-budget-0.5", 10, 0, "", "", "ok", 10, 100, 40, 100, "40.00", 5, 50, "10.00", 2, 0, 1, 0, 0),
            ("alpha-app", 2, "no-ddb-heuristics-extra-phase-budget-0.5", 20, 0, "", "", "ok", 12, 110, 42, 100, "42.00", 6, 50, "12.00", 2, 0, 1, 0, 0),
            ("alpha-app", 1, "ddb-heuristics-no-insertions-extra-phase-budget-0.5", 10, 0, "", "", "ok", 15, 120, 50, 100, "50.00", 8, 50, "16.00", 3, 1, 2, 500, 0),
            ("alpha-app", 2, "ddb-heuristics-with-insertions-extra-phase-budget-0.5", 20, 0, "", "", "ok", 20, 130, 60, 100, "", 10, 50, "20.00", 5, 1, 3, 900, 4),
            ("alpha-app", 3, "ddb-heuristics-with-insertions-extra-phase-budget-0.5", 30, "", "", "", "missing", "", "", "", "", "", "", "", "", "", "", "", "", ""),
            ("beta-app", 1, "no-ddb-heuristics", 11, 0, "", "", "ok", 8, 90, 20, 200, "10.00", 2, 40, "5.00", 1, 0, 0, 0, 0),
            ("beta-app", 1, "ddb-heuristics-with-insertions-extra-phase-budget-0.5", 11, 0, "", "", "ok", 14, 95, 34, 200, "17.00", 4, 40, "10.00", 3, 0, 1, 300, 2),
        ]
        with path.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            writer.writerow(fields)
            writer.writerows(rows)

    def test_generates_valid_svg_and_html_grouped_by_app_and_mode(self):
        """Default invocation generates both a valid SVG and self-contained HTML explorer."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            csv_path = root / "comparison-summary.csv"
            self._write_sample_csv(csv_path)

            completed = subprocess.run(
                [sys.executable, str(SCRIPT), "--input", str(csv_path), "--no-open"],
                capture_output=True, text=True,
            )
            self.assertEqual(0, completed.returncode, completed.stdout + completed.stderr)

            svg_path = root / "line-coverage-by-mode.svg"
            html_path = root / "line-coverage-by-mode.html"
            self.assertTrue(svg_path.is_file())
            self.assertTrue(html_path.is_file())

            svg_text = svg_path.read_text(encoding="utf-8")
            tree = ET.fromstring(svg_text)
            self.assertTrue(tree.tag.endswith("svg"))
            self.assertIn("alpha-app", svg_text)
            self.assertIn("beta-app", svg_text)
            # Computed fallback 60/100 = 60.00% and 1 missing cycle for alpha-app
            self.assertIn("60.00% (n=1+1m)", svg_text)
            self.assertIn("+19.00pp", svg_text)

            html_text = html_path.read_text(encoding="utf-8")
            match = re.search(r"const DATA = (\{.*?\});", html_text)
            self.assertIsNotNone(match)
            payload = json.loads(match.group(1).replace("<\\/", "</"))
            self.assertEqual(6, len(payload["records"]))
            self.assertEqual(1, len(payload["missing"]))

    def test_single_app_and_budget_filter_svg_only(self):
        """Filtering by app and budget writes only the requested SVG output cleanly."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            csv_path = root / "comparison-summary.csv"
            self._write_sample_csv(csv_path)
            out_svg = root / "custom" / "beta.svg"

            completed = subprocess.run(
                [
                    sys.executable, str(SCRIPT),
                    "--input", str(csv_path),
                    "--output", str(out_svg),
                    "--app", "beta-app",
                    "--budget", "0.5",
                    "--shared-scale",
                ],
                capture_output=True, text=True,
            )
            self.assertEqual(0, completed.returncode, completed.stdout + completed.stderr)
            self.assertTrue(out_svg.is_file())
            self.assertFalse(out_svg.with_suffix(".html").exists())
            svg_text = out_svg.read_text(encoding="utf-8")
            ET.fromstring(svg_text)
            self.assertIn("beta-app", svg_text)
            self.assertNotIn("alpha-app", svg_text)
            self.assertIn("Shared X-axis", svg_text)

    def test_missing_csv_exits_nonzero(self):
        """A nonexistent CSV reports a clean error instead of creating empty files."""
        with tempfile.TemporaryDirectory() as temporary:
            missing = Path(temporary) / "does-not-exist.csv"
            completed = subprocess.run(
                [sys.executable, str(SCRIPT), "--input", str(missing)],
                capture_output=True, text=True,
            )
            self.assertNotEqual(0, completed.returncode)
            self.assertIn("does not exist", completed.stderr)

    def test_opens_html_in_chrome_executable_by_default(self):
        """Without --no-open, main() launches Chrome with the generated HTML file URI."""
        spec = importlib.util.spec_from_file_location("plot_wb_comparison", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            csv_path = root / "comparison-summary.csv"
            self._write_sample_csv(csv_path)
            fake_chrome = root / "chrome.exe"
            fake_chrome.write_text("stub", encoding="utf-8")

            with mock.patch.dict("os.environ", {"EMB_NO_OPEN_BROWSER": ""}), \
                 mock.patch.object(module.subprocess, "Popen") as popen_mock:
                module.main(["--input", str(csv_path), "--chrome-path", str(fake_chrome)])

            html_uri = (root / "line-coverage-by-mode.html").resolve().as_uri()
            popen_mock.assert_called_once()
            launched_cmd = popen_mock.call_args.args[0]
            self.assertEqual([str(fake_chrome), html_uri], launched_cmd)


if __name__ == "__main__":
    unittest.main()
