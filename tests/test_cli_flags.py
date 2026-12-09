"""
Unit and Integration Test Suite: CLI Flags and main.py Integration.
Tests --reset-seen, --force, --ignore-seen, decoupled scraper fallbacks,
and actionable deduplication UX logging.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from main import parse_args, run_pipeline
from src.deduplication.deduplicator import DeduplicationEngine
from src.models.listing import RentalListing


class TestCLIFlags(unittest.TestCase):
    """Test suite for CLI arguments, deduplication UX, and main.py integration."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.mkdtemp()
        self.seen_file = os.path.join(self.temp_dir, "seen_listings.json")
        self.csv_file = os.path.join(self.temp_dir, "results.csv")
        self.json_file = os.path.join(self.temp_dir, "results.json")
        self.cache_file = os.path.join(self.temp_dir, "test_cache.db")

        # Initialize an empty seen listings file
        with open(self.seen_file, "w", encoding="utf-8") as f:
            json.dump({"version": "1.0", "total_seen": 0, "listings": {}}, f)

    def tearDown(self) -> None:
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_parse_args_flags_parsing(self) -> None:
        """Verify argparse correctly parses --reset-seen, --force, and --ignore-seen."""
        args_reset = parse_args(["--reset-seen"])
        self.assertTrue(args_reset.reset_seen)
        self.assertFalse(args_reset.force)

        args_force = parse_args(["--force"])
        self.assertTrue(args_force.force)
        self.assertFalse(args_force.reset_seen)

        args_alias = parse_args(["--ignore-seen"])
        self.assertTrue(args_alias.force)

        args_both = parse_args(["--reset-seen", "--force"])
        self.assertTrue(args_both.reset_seen)
        self.assertTrue(args_both.force)

    def test_reset_seen_standalone_exits_cleanly(self) -> None:
        """--reset-seen alone clears seen store, returns status success, and does not run ingestion."""
        # Pre-seed seen store with dummy data
        engine = DeduplicationEngine(storage_path=self.seen_file)
        engine.mark_seen({
            "id": "item_1",
            "source": "sample",
            "country": "Poland",
            "city": "Warsaw",
            "price_pln": 3000,
        })
        engine.save()
        self.assertEqual(len(engine), 1)

        args = parse_args(["--reset-seen", "--seen-file", self.seen_file])
        stats = run_pipeline(args)

        self.assertEqual(stats["status"], "success")
        self.assertEqual(stats["mode"], "Reset Seen")
        self.assertEqual(stats["raw_count"], 0)
        self.assertEqual(stats["new_count"], 0)

        # Confirm file was reset
        reloaded = DeduplicationEngine(storage_path=self.seen_file)
        self.assertEqual(len(reloaded), 0)

    def test_reset_seen_with_sample_resets_and_ingests(self) -> None:
        """--reset-seen combined with --sample clears store prior to ingestion."""
        # Pre-seed seen store with Warsaw sample 1
        engine = DeduplicationEngine(storage_path=self.seen_file)
        engine.mark_seen({
            "id": "sample_wa_01",
            "source": "sample",
            "country": "Poland",
            "city": "Warsaw",
            "url": "https://rentsearch.local/listings/sample_wa_01",
            "price_pln": 3800,
            "latitude": 52.2300,
            "longitude": 21.0100,
        })
        engine.save()
        self.assertEqual(len(engine), 1)

        args = parse_args([
            "--reset-seen",
            "--sample",
            "--city", "warsaw",
            "--limit", "1",
            "--mock-ai",
            "--seen-file", self.seen_file,
            "--output-csv", self.csv_file,
            "--output-json", self.json_file,
        ])
        stats = run_pipeline(args)

        self.assertEqual(stats["status"], "success")
        self.assertEqual(stats["raw_count"], 1)
        self.assertEqual(stats["duplicates_skipped"], 0)
        self.assertEqual(stats["new_count"], 1)
        self.assertEqual(stats["exported_count"], 1)

    def test_force_flag_bypasses_historical_deduplication(self) -> None:
        """--force bypasses historical deduplication so previously seen listings are processed."""
        args_normal = parse_args([
            "--sample",
            "--city", "warsaw",
            "--limit", "1",
            "--mock-ai",
            "--seen-file", self.seen_file,
            "--output-csv", self.csv_file,
            "--output-json", self.json_file,
        ])
        # First run: should process 1 listing
        stats1 = run_pipeline(args_normal)
        self.assertEqual(stats1["new_count"], 1)

        # Second run without force: should skip listing as duplicate
        stats2 = run_pipeline(args_normal)
        self.assertEqual(stats2["new_count"], 0)
        self.assertEqual(stats2["duplicates_skipped"], 1)

        # Third run WITH --force: should bypass historical seen check and re-process listing
        args_force = parse_args([
            "--sample",
            "--city", "warsaw",
            "--limit", "1",
            "--mock-ai",
            "--force",
            "--seen-file", self.seen_file,
            "--output-csv", self.csv_file,
            "--output-json", self.json_file,
        ])
        stats3 = run_pipeline(args_force)
        self.assertEqual(stats3["new_count"], 1)
        self.assertEqual(stats3["duplicates_skipped"], 0)

    def test_ignore_seen_alias_bypasses_historical_deduplication(self) -> None:
        """--ignore-seen alias functions identically to --force."""
        args_normal = parse_args([
            "--sample",
            "--city", "warsaw",
            "--limit", "1",
            "--mock-ai",
            "--seen-file", self.seen_file,
            "--output-csv", self.csv_file,
            "--output-json", self.json_file,
        ])
        run_pipeline(args_normal)

        # Run with --ignore-seen
        args_alias = parse_args([
            "--sample",
            "--city", "warsaw",
            "--limit", "1",
            "--mock-ai",
            "--ignore-seen",
            "--seen-file", self.seen_file,
            "--output-csv", self.csv_file,
            "--output-json", self.json_file,
        ])
        stats = run_pipeline(args_alias)
        self.assertEqual(stats["new_count"], 1)

    def test_actionable_tip_logged_when_all_seen(self) -> None:
        """Verify the exact required tip message is logged when new_count == 0 and raw_count > 0."""
        args_normal = parse_args([
            "--sample",
            "--city", "warsaw",
            "--limit", "1",
            "--mock-ai",
            "--seen-file", self.seen_file,
            "--output-csv", self.csv_file,
            "--output-json", self.json_file,
        ])
        run_pipeline(args_normal)

        # Capture logs on second run
        with self.assertLogs("rentsearch.main", level="INFO") as cm:
            run_pipeline(args_normal)
            expected_tip = "Tip: Use --force or --reset-seen to re-process existing listings"
            found = any(expected_tip in log_line for log_line in cm.output)
            self.assertTrue(found, f"Expected tip not found in logs: {cm.output}")

    def test_live_fallback_decoupling_triggers_city_level_fallback(self) -> None:
        """When live scrapers return 0 listings, city-level fallback gracefully loads sample data."""
        with patch("src.scrapers.otodom.OtodomScraper.fetch_listings", return_value=[]):
            with patch("src.scrapers.olx.OlxScraper.fetch_listings", return_value=[]):
                args = parse_args([
                    "--live",
                    "--city", "warsaw",
                    "--limit", "2",
                    "--mock-ai",
                    "--seen-file", self.seen_file,
                    "--output-csv", self.csv_file,
                    "--output-json", self.json_file,
                ])
                with self.assertLogs("rentsearch.main", level="WARNING") as cm:
                    stats = run_pipeline(args)
                    self.assertGreater(stats["raw_count"], 0)
                    expected_warning = "All live scrapers for Warsaw yielded 0 listings. Gracefully falling back to sample listings for Warsaw."
                    found = any(expected_warning in line for line in cm.output)
                    self.assertTrue(found, f"Expected warning not found in logs: {cm.output}")


if __name__ == "__main__":
    unittest.main()
