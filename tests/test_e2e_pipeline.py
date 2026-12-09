"""
End-to-End Integration Test Suite for RentSearch Pipeline (tests/test_e2e_pipeline.py).
Verifies the complete execution pipeline from listing ingestion through deduplication,
geospatial enrichment, multimodal AI analysis, local CSV/JSON export, and Google Sheets
mock synchronization.

Executes `python main.py` as an isolated subprocess with hermetic temporary directory
state to guarantee zero repository data pollution.
"""

from __future__ import annotations

import csv
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.export.local_export import EXPORT_COLUMNS
from src.export.mock_webhook_server import MockWebhookServer

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PYTHON_EXE = sys.executable
MAIN_SCRIPT = PROJECT_ROOT / "main.py"


def run_pipeline(
    args: List[str],
    env_overrides: Optional[Dict[str, str]] = None,
    cwd: Optional[Path] = None,
    timeout: float = 60.0,
) -> subprocess.CompletedProcess:
    """
    Executes main.py CLI pipeline in a controlled subprocess with hermetic environment.
    """
    env = os.environ.copy()
    env["PYTHONPATH"] = str(PROJECT_ROOT)
    env["MOCK_AI"] = "true"  # Hermetic safety: default to mock AI
    env["RENTSEARCH_MOCK_GEO"] = "true"  # Hermetic safety: zero network calls to OSM/Overpass
    if env_overrides:
        env.update(env_overrides)

    cmd = [PYTHON_EXE, str(MAIN_SCRIPT)] + args
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        env=env,
        cwd=str(cwd or PROJECT_ROOT),
        timeout=timeout,
    )


class BaseE2ETestCase(unittest.TestCase):
    """Base test case providing isolated temporary storage directories and environment overrides."""

    def setUp(self) -> None:
        self.test_dir = tempfile.TemporaryDirectory()
        self.temp_path = Path(self.test_dir.name).resolve()

        self.seen_path = self.temp_path / "seen_listings.json"
        self.csv_path = self.temp_path / "results.csv"
        self.json_path = self.temp_path / "results.json"
        self.cache_path = self.temp_path / "spatial_cache.db"

        self.env_overrides = {
            "SEEN_LISTINGS_PATH": str(self.seen_path),
            "RESULTS_CSV_PATH": str(self.csv_path),
            "RESULTS_JSON_PATH": str(self.json_path),
            "SPATIAL_CACHE_PATH": str(self.cache_path),
            "RENTSEARCH_DATA_DIR": str(self.temp_path),
            "MOCK_AI": "true",
            "RENTSEARCH_MOCK_GEO": "true",
        }

        # Common path CLI arguments to pass for isolated execution
        self.common_path_args = [
            "--seen-path", str(self.seen_path),
            "--csv-path", str(self.csv_path),
            "--json-path", str(self.json_path),
        ]

    def tearDown(self) -> None:
        try:
            self.test_dir.cleanup()
        except OSError:
            pass

    def get_run_args(self, extra_args: List[str]) -> List[str]:
        """Combine common path arguments with test-specific flags."""
        return self.common_path_args + extra_args


class TestE2EBaselineAndOutputs(BaseE2ETestCase):
    """Test Case 1 & Test Case 2: Baseline Sample Run and Export File Verification."""

    def test_baseline_sample_run_exit_code_zero(self) -> None:
        """TC1: Baseline sample execution exits with code 0 and logs summary."""
        args = self.get_run_args(["--sample", "--mock-ai"])
        res = run_pipeline(args, env_overrides=self.env_overrides)

        self.assertEqual(
            res.returncode,
            0,
            f"Expected exit code 0, got {res.returncode}.\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}",
        )
        self.assertTrue(self.csv_path.exists(), "results.csv was not generated")
        self.assertTrue(self.json_path.exists(), "results.json was not generated")
        self.assertTrue(self.seen_path.exists(), "seen_listings.json was not generated")

    def test_csv_output_file_format_and_bom(self) -> None:
        """TC2: Output CSV file contains UTF-8-SIG BOM, exact 35 canonical columns, and 6 valid rows."""
        args = self.get_run_args(["--sample", "--mock-ai"])
        res = run_pipeline(args, env_overrides=self.env_overrides)
        self.assertEqual(res.returncode, 0, f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}")

        # 1. Byte verification for UTF-8-SIG BOM
        with open(self.csv_path, "rb") as f:
            bom = f.read(3)
            self.assertEqual(bom, b"\xef\xbb\xbf", "CSV missing UTF-8 BOM (\\xef\\xbb\\xbf)")

        # 2. Schema and header validation
        with open(self.csv_path, "r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            headers = reader.fieldnames or []
            self.assertEqual(
                headers,
                EXPORT_COLUMNS,
                f"CSV headers do not match 35 canonical columns.\nGot: {headers}\nExpected: {EXPORT_COLUMNS}",
            )
            rows = list(reader)

        # 3. Row count: 3 Warsaw + 3 Venezia = 6 listings
        self.assertEqual(len(rows), 6, f"Expected 6 rows in results.csv, found {len(rows)}")

        poland_rows = [r for r in rows if r["country"].lower() == "poland"]
        italy_rows = [r for r in rows if r["country"].lower() == "italy"]
        self.assertEqual(len(poland_rows), 3, "Expected 3 Poland rows in CSV")
        self.assertEqual(len(italy_rows), 3, "Expected 3 Italy rows in CSV")

        # 4. Polish and Italian diacritic and text checks
        poland_titles = " ".join(r["title"] for r in poland_rows)
        self.assertTrue(
            any(char in poland_titles for char in ["Mokotów", "Śródmieście", "Praga", "kawalerka", "zł"]),
            "Polish diacritics corrupted or missing in CSV titles",
        )

        # 5. Numerical integrity
        for r in rows:
            price = float(r["effective_price"])
            self.assertGreater(price, 0.0)
            area = float(r["area_sqm"])
            self.assertGreater(area, 0.0)
            rooms = int(r["rooms"])
            self.assertGreaterEqual(rooms, 1)
            score = int(r["suitability_score"])
            self.assertGreaterEqual(score, 0)
            self.assertLessEqual(score, 100)

            # Formula injection safety (CWE-1236)
            for val in r.values():
                if val:
                    self.assertFalse(val.startswith("="), f"Unsanitized formula found: {val}")

    def test_json_output_file_valid_rfc8259(self) -> None:
        """TC2: Output JSON file is valid RFC 8259 syntax containing 6 items with 35 keys."""
        args = self.get_run_args(["--sample", "--mock-ai"])
        res = run_pipeline(args, env_overrides=self.env_overrides)
        self.assertEqual(res.returncode, 0, f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}")

        with open(self.json_path, "r", encoding="utf-8") as f:
            data = json.load(f)

        self.assertIsInstance(data, list)
        self.assertEqual(len(data), 6)

        for item in data:
            self.assertIsInstance(item, dict)
            for col in EXPORT_COLUMNS:
                self.assertIn(col, item, f"Missing canonical key '{col}' in JSON item")

            # Check no NaN or Infinity exists
            for k, v in item.items():
                if isinstance(v, float):
                    self.assertFalse(
                        str(v) in ("nan", "inf", "-inf"),
                        f"Non-compliant float '{v}' in JSON item key '{k}'",
                    )


class TestE2EDeduplicationLifecycle(BaseE2ETestCase):
    """Test Case 3: Incremental Deduplication Lifecycle & Dry-Run Mode."""

    def test_incremental_deduplication_lifecycle(self) -> None:
        """
        TC3: Three-run lifecycle:
        Run 1: 6 listings processed -> seen_listings.json stores 6.
        Run 2: Identical listings -> 0 new listings processed.
        Run 3: New listing injected -> exactly 1 new listing processed.
        """
        # Run 1: Fresh ingestion
        args1 = self.get_run_args(["--sample", "--mock-ai"])
        res1 = run_pipeline(args1, env_overrides=self.env_overrides)
        self.assertEqual(res1.returncode, 0, f"Run 1 failed: {res1.stderr}")

        with open(self.seen_path, "r", encoding="utf-8") as f:
            seen_data = json.load(f)
        initial_seen_count = len(seen_data.get("listings", seen_data))
        self.assertEqual(initial_seen_count, 6, "Expected 6 listings in seen_listings.json after Run 1")

        # Run 2: Re-run with identical sample data
        args2 = self.get_run_args(["--sample", "--mock-ai"])
        res2 = run_pipeline(args2, env_overrides=self.env_overrides)
        self.assertEqual(res2.returncode, 0, f"Run 2 failed: {res2.stderr}")

        # Confirm stdout reports 0 new listings or deduplication skip
        combined_stdout = res2.stdout.lower()
        self.assertTrue(
            "0 new listings" in combined_stdout
            or "no new listings" in combined_stdout
            or "skipped" in combined_stdout
            or "0 listings" in combined_stdout,
            f"Expected deduplication skip message in stdout:\n{res2.stdout}",
        )

        with open(self.seen_path, "r", encoding="utf-8") as f:
            seen_data_run2 = json.load(f)
        self.assertEqual(
            len(seen_data_run2.get("listings", seen_data_run2)),
            6,
            "seen_listings count should not change after redundant Run 2",
        )

        # Run 3: Inject a new 7th listing into a custom sample file
        custom_sample_file = self.temp_path / "custom_sample_warsaw.json"
        with open(PROJECT_ROOT / "data" / "sample_listings_warsaw.json", "r", encoding="utf-8") as f:
            raw_warsaw = json.load(f)

        new_listing = dict(raw_warsaw[0])
        new_listing["id"] = "sample_wa_99_new"
        new_listing["url"] = "https://www.otodom.pl/pl/oferta/nowa-unikalna-oferta-ID9999"
        new_listing["latitude"] = 52.2100
        new_listing["longitude"] = 21.0200
        new_listing["effective_price"] = 4200.0
        new_listing["price_pln"] = 4200.0

        raw_warsaw.append(new_listing)
        with open(custom_sample_file, "w", encoding="utf-8") as f:
            json.dump(raw_warsaw, f, indent=2)

        env3 = dict(self.env_overrides)
        env3["WARSAW_SAMPLE_PATH"] = str(custom_sample_file)

        args3 = self.get_run_args(["--sample", "--mock-ai", "--city", "warsaw"])
        res3 = run_pipeline(args3, env_overrides=env3)
        self.assertEqual(res3.returncode, 0, f"Run 3 failed: {res3.stderr}")

        with open(self.seen_path, "r", encoding="utf-8") as f:
            seen_data_run3 = json.load(f)
        final_count = len(seen_data_run3.get("listings", seen_data_run3))
        self.assertEqual(final_count, 7, f"Expected 7 seen listings after Run 3, found {final_count}")

    def test_dry_run_mode_does_not_mutate_disk(self) -> None:
        """TC7 / TC3: --dry-run processes pipeline in-memory without creating or mutating disk state."""
        args = self.get_run_args(["--sample", "--mock-ai", "--dry-run"])
        res = run_pipeline(args, env_overrides=self.env_overrides)
        self.assertEqual(res.returncode, 0, f"Dry-run failed: {res.stderr}")

        self.assertFalse(self.seen_path.exists(), "Dry run must not create seen_listings.json")
        self.assertFalse(self.csv_path.exists(), "Dry run must not create results.csv")
        self.assertFalse(self.json_path.exists(), "Dry run must not create results.json")
        self.assertTrue(
            "dry-run" in res.stdout.lower() or "dry run" in res.stdout.lower(),
            f"Expected dry-run notification in stdout:\n{res.stdout}",
        )


class TestE2ECityFiltering(BaseE2ETestCase):
    """Test Case 4: City Filtering Verification."""

    def test_city_filter_warsaw_only(self) -> None:
        """TC4: --city warsaw loads only Warsaw listings."""
        args = self.get_run_args(["--sample", "--mock-ai", "--city", "warsaw"])
        res = run_pipeline(args, env_overrides=self.env_overrides)
        self.assertEqual(res.returncode, 0, f"Warsaw filter failed: {res.stderr}")

        with open(self.csv_path, "r", encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f))

        self.assertEqual(len(rows), 3)
        for r in rows:
            self.assertEqual(r["country"].lower(), "poland")
            self.assertEqual(r["currency"], "PLN")
            self.assertIn(r["city"].lower(), ("warsaw", "warszawa"))

    def test_city_filter_venezia_only(self) -> None:
        """TC4: --city venezia loads only Venezia listings."""
        args = self.get_run_args(["--sample", "--mock-ai", "--city", "venezia"])
        res = run_pipeline(args, env_overrides=self.env_overrides)
        self.assertEqual(res.returncode, 0, f"Venezia filter failed: {res.stderr}")

        with open(self.csv_path, "r", encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f))

        self.assertEqual(len(rows), 3)
        for r in rows:
            self.assertEqual(r["country"].lower(), "italy")
            self.assertEqual(r["currency"], "EUR")
            self.assertIn(r["city"].lower(), ("venezia", "venice", "mestre", "venezia (mestre)"))

    def test_city_filter_aliases_and_case_insensitivity(self) -> None:
        """TC4: Aliases ('warszawa', 'WARSAW') and case-insensitivity work seamlessly."""
        for city_arg in ["warszawa", "WARSAW"]:
            # Clean temp files
            if self.csv_path.exists():
                self.csv_path.unlink()
            if self.seen_path.exists():
                self.seen_path.unlink()

            args = self.get_run_args(["--sample", "--mock-ai", "--city", city_arg])
            res = run_pipeline(args, env_overrides=self.env_overrides)
            self.assertEqual(res.returncode, 0, f"Failed for alias city={city_arg}: {res.stderr}")
            with open(self.csv_path, "r", encoding="utf-8-sig") as f:
                rows = list(csv.DictReader(f))
            self.assertEqual(len(rows), 3, f"Expected 3 listings for city={city_arg}")


class TestE2EAIToggleAndModes(BaseE2ETestCase):
    """Test Case 5: AI Toggle & Mock Mode."""

    def test_no_ai_bypasses_analysis(self) -> None:
        """TC5: --no-ai bypasses AI analysis without errors; outputs have null/default AI fields."""
        args = self.get_run_args(["--sample", "--no-ai"])
        res = run_pipeline(args, env_overrides=self.env_overrides)
        self.assertEqual(res.returncode, 0, f"--no-ai run failed: {res.stderr}")

        with open(self.csv_path, "r", encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f))

        self.assertEqual(len(rows), 6)
        for r in rows:
            # When AI is bypassed, fields are empty or set to "Not Evaluated"
            self.assertEqual(r["suitability_score"], "")
            self.assertEqual(r["renovation_grade"], "")
            self.assertEqual(r["pet_policy"], "")
            self.assertIn(r["red_flags"], ("Not Evaluated", ""))
            self.assertEqual(r["ai_summary"], "")

    def test_mock_ai_deterministic_scoring(self) -> None:
        """TC5: --mock-ai generates deterministic rule-based analysis without external API calls."""
        args = self.get_run_args(["--sample", "--mock-ai"])
        res = run_pipeline(args, env_overrides=self.env_overrides)
        self.assertEqual(res.returncode, 0, f"--mock-ai run failed: {res.stderr}")

        with open(self.csv_path, "r", encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f))

        self.assertEqual(len(rows), 6)
        for r in rows:
            score = int(r["suitability_score"])
            self.assertGreaterEqual(score, 0)
            self.assertLessEqual(score, 100)
            self.assertIn(r["renovation_grade"], ["Luxury", "Modern", "Good", "Dated", "Needs Renovation"])
            self.assertIn(r["pet_policy"], ["Allowed", "Forbidden", "Negotiable", "Unknown"])
            self.assertTrue(len(r["ai_summary"]) > 5)
            self.assertGreater(float(r["true_monthly_cost"]), 0.0)


class TestE2EGoogleSheetsSync(BaseE2ETestCase):
    """Test Case 6: Full Google Sheets Mock Synchronization."""

    def test_sync_sheets_mock_webhook_full_partitioning(self) -> None:
        """TC6: Spawns MockWebhookServer on port 0; validates dual tab partitioning."""
        with MockWebhookServer(simulate_redirect=True) as server:
            args = self.get_run_args([
                "--sample",
                "--mock-ai",
                "--sync-sheets",
                "--sheets-url", server.url,
            ])
            res = run_pipeline(args, env_overrides=self.env_overrides)

            self.assertEqual(
                res.returncode,
                0,
                f"Sync execution failed.\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}",
            )

            # Assert mock server received requests for both tabs
            self.assertGreaterEqual(len(server.received_payloads), 2, "Expected at least 2 partitioned webhook payloads")

            tabs = {p.get("sheet_tab"): p for p in server.received_payloads}
            self.assertIn("Poland (Warszawa)", tabs, "Poland tab payload missing")
            self.assertIn("Italy (Venezia)", tabs, "Italy tab payload missing")

            poland_payload = tabs["Poland (Warszawa)"]
            self.assertEqual(poland_payload.get("currency"), "PLN")
            self.assertEqual(len(poland_payload.get("items", [])), 3)

            italy_payload = tabs["Italy (Venezia)"]
            self.assertEqual(italy_payload.get("currency"), "EUR")
            self.assertEqual(len(italy_payload.get("items", [])), 3)

            # Validate payload item content
            item = poland_payload["items"][0]
            self.assertIn("title", item)
            self.assertIn("effective_price", item)
            self.assertIn("suitability_score", item)
            self.assertIn("renovation_grade", item)
            self.assertIn("hazard_flags", item)

    def test_sync_sheets_unconfigured_skips_gracefully(self) -> None:
        """TC6: Omitting --sync-sheets skips webhook post without errors."""
        args = self.get_run_args(["--sample", "--mock-ai"])
        res = run_pipeline(args, env_overrides=self.env_overrides)
        self.assertEqual(res.returncode, 0, f"Unconfigured sheets failed: {res.stderr}")
        self.assertTrue(self.csv_path.exists())


class TestE2EBoundariesAndErrors(BaseE2ETestCase):
    """Test Case 7: Boundaries, Limits, and Error Handling."""

    def test_limit_one_restricts_listings(self) -> None:
        """TC7: --limit 1 processes at most 1 listing per city."""
        args = self.get_run_args(["--sample", "--mock-ai", "--limit", "1"])
        res = run_pipeline(args, env_overrides=self.env_overrides)
        self.assertEqual(res.returncode, 0, f"--limit 1 failed: {res.stderr}")

        with open(self.csv_path, "r", encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f))

        # 1 Warsaw + 1 Venezia = 2 listings
        self.assertEqual(len(rows), 2, f"Expected 2 listings with --limit 1, found {len(rows)}")

    def test_limit_zero_graceful_noop(self) -> None:
        """TC7: --limit 0 handles zero listings gracefully without crash."""
        args = self.get_run_args(["--sample", "--mock-ai", "--limit", "0"])
        res = run_pipeline(args, env_overrides=self.env_overrides)
        self.assertEqual(res.returncode, 0, f"--limit 0 failed: {res.stderr}")

    def test_invalid_city_argument_fails(self) -> None:
        """TC7: Invalid city --city atlantis returns non-zero exit code (code 2) and clear error."""
        args = self.get_run_args(["--sample", "--city", "atlantis"])
        res = run_pipeline(args, env_overrides=self.env_overrides)
        self.assertNotEqual(res.returncode, 0, "Pipeline should exit with non-zero on invalid city")
        combined_output = (res.stderr + res.stdout).lower()
        self.assertTrue(
            "atlantis" in combined_output or "invalid choice" in combined_output or "invalid city" in combined_output,
            f"Expected error message mentioning invalid choice in:\n{res.stderr}\n{res.stdout}",
        )

    def test_corrupt_seen_listings_recovers_gracefully(self) -> None:
        """TC7: Corrupt seen_listings.json triggers backup and reinitializes cleanly."""
        with open(self.seen_path, "w", encoding="utf-8") as f:
            f.write("{corrupt_json_syntax: true, missing_quotes")

        args = self.get_run_args(["--sample", "--mock-ai"])
        res = run_pipeline(args, env_overrides=self.env_overrides)
        self.assertEqual(res.returncode, 0, f"Pipeline failed on corrupt seen file: {res.stderr}")

        # Check backup file was created in temp dir
        corrupt_backups = list(self.temp_path.glob("seen_listings.corrupt.*"))
        self.assertTrue(len(corrupt_backups) >= 1, "Corrupt store backup was not created")

        # And clean seen file now exists with 6 records
        with open(self.seen_path, "r", encoding="utf-8") as f:
            seen_data = json.load(f)
        self.assertEqual(len(seen_data.get("listings", seen_data)), 6)


if __name__ == "__main__":
    unittest.main()
