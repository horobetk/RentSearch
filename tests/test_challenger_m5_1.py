"""
Adversarial Stress Test Suite: Challenger M5.1
Empirically stress-testing main.py CLI Entry Point, Flag Combinations,
Environment Variables, Dry-Run Invariants, Process Signaling, and Settings.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PYTHON_EXE = sys.executable
MAIN_SCRIPT = PROJECT_ROOT / "main.py"


def compute_file_hash(path: Path) -> Optional[str]:
    """Compute SHA-256 hash of a file if it exists, else None."""
    if not path.is_file():
        return None
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(65536):
            h.update(chunk)
    return h.hexdigest()


def run_cli(
    args: List[str],
    env_overrides: Optional[Dict[str, str]] = None,
    cwd: Optional[Path] = None,
    timeout: float = 60.0,
) -> subprocess.CompletedProcess:
    """Execute main.py CLI in an isolated subprocess."""
    env = os.environ.copy()
    env["PYTHONPATH"] = str(PROJECT_ROOT)
    env["RENTSEARCH_MOCK_GEO"] = "true"  # Hermetic offline safety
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


class BaseChallengerTestCase(unittest.TestCase):
    """Base fixture creating isolated sandboxed filesystem state for each test."""

    def setUp(self) -> None:
        self.sandbox = tempfile.TemporaryDirectory()
        self.sandbox_path = Path(self.sandbox.name).resolve()

        self.seen_path = self.sandbox_path / "seen_listings.json"
        self.csv_path = self.sandbox_path / "results.csv"
        self.json_path = self.sandbox_path / "results.json"
        self.cache_path = self.sandbox_path / "cache" / "geospatial_cache.db"

        self.default_env = {
            "SEEN_LISTINGS_PATH": str(self.seen_path),
            "RESULTS_CSV_PATH": str(self.csv_path),
            "RESULTS_JSON_PATH": str(self.json_path),
            "SPATIAL_CACHE_PATH": str(self.cache_path),
            "RENTSEARCH_DATA_DIR": str(self.sandbox_path),
            "RENTSEARCH_MOCK_GEO": "true",
            "MOCK_AI": "true",
        }

        self.base_args = [
            "--seen-path", str(self.seen_path),
            "--csv-path", str(self.csv_path),
            "--json-path", str(self.json_path),
        ]

    def tearDown(self) -> None:
        try:
            self.sandbox.cleanup()
        except OSError:
            pass


class TestBoundaryAndConflictingFlags(BaseChallengerTestCase):
    """Stress testing Vector 1: Boundary conditions and conflicting CLI flags."""

    def test_conflicting_sample_and_live_flags_rejected(self) -> None:
        """Simultaneous --sample and --live must be rejected with exit code 2."""
        res = run_cli(["--sample", "--live"], env_overrides=self.default_env)
        self.assertEqual(res.returncode, 2, f"Expected exit code 2, got {res.returncode}")
        self.assertIn("not allowed with argument", res.stderr)
        self.assertIn("--live", res.stderr)

    def test_conflicting_no_ai_and_mock_ai_flags_rejected(self) -> None:
        """Simultaneous --no-ai and --mock-ai must be rejected with exit code 2."""
        res = run_cli(["--sample", "--no-ai", "--mock-ai"], env_overrides=self.default_env)
        self.assertEqual(res.returncode, 2, f"Expected exit code 2, got {res.returncode}")
        self.assertIn("not allowed with argument", res.stderr)
        self.assertIn("--mock-ai", res.stderr)

    def test_negative_limit_rejection(self) -> None:
        """Negative limits (--limit -1, --limit -99) must be rejected with exit code 2."""
        for neg_val in ["-1", "-99", "-9999"]:
            with self.subTest(limit=neg_val):
                res = run_cli(["--sample", "--limit", neg_val], env_overrides=self.default_env)
                self.assertEqual(res.returncode, 2, f"Limit {neg_val} expected code 2, got {res.returncode}")
                self.assertIn("non-negative integer", res.stderr)

    def test_non_numeric_limit_rejection(self) -> None:
        """Non-numeric limits (--limit abc, 1.5, empty string) must be rejected with exit code 2."""
        for invalid_val in ["abc", "1.5", "ten", ""]:
            with self.subTest(limit=invalid_val):
                res = run_cli(["--sample", "--limit", invalid_val], env_overrides=self.default_env)
                self.assertEqual(res.returncode, 2, f"Limit {invalid_val} expected code 2, got {res.returncode}")

    def test_enormous_limit_graceful_handling(self) -> None:
        """Enormous limit (--limit 999999) must execute gracefully without crashing."""
        res = run_cli(
            self.base_args + ["--sample", "--mock-ai", "--limit", "999999"],
            env_overrides=self.default_env,
        )
        self.assertEqual(res.returncode, 0, f"Enormous limit failed with code {res.returncode}: {res.stderr}")
        self.assertIn("SUCCESS", res.stdout)
        self.assertIn("6 listings collected", res.stdout)
        self.assertTrue(self.csv_path.exists())
        self.assertTrue(self.json_path.exists())

    def test_pathological_city_empty_string_defaults_to_all(self) -> None:
        """--city '' must default to all cities (Warsaw + Venezia) and exit 0."""
        res = run_cli(
            self.base_args + ["--sample", "--mock-ai", "--city", ""],
            env_overrides=self.default_env,
        )
        self.assertEqual(res.returncode, 0, f"--city '' failed: {res.stderr}")
        self.assertIn("TARGET CITY:              ALL", res.stdout.upper())
        self.assertIn("6 listings collected", res.stdout)

    def test_pathological_city_whitespace_padded_warsaw(self) -> None:
        """--city '  Warszawa  ' must trim and resolve to Warsaw with exit code 0."""
        res = run_cli(
            self.base_args + ["--sample", "--mock-ai", "--city", "  Warszawa  "],
            env_overrides=self.default_env,
        )
        self.assertEqual(res.returncode, 0, f"Whitespace Warszawa failed: {res.stderr}")
        self.assertIn("TARGET CITY:              WARSAW", res.stdout.upper())
        self.assertIn("3 listings collected", res.stdout)

    def test_pathological_city_venezia_mestre_synonym(self) -> None:
        """--city 'Venezia (Mestre)' must resolve to Venezia with exit code 0."""
        res = run_cli(
            self.base_args + ["--sample", "--mock-ai", "--city", "Venezia (Mestre)"],
            env_overrides=self.default_env,
        )
        self.assertEqual(res.returncode, 0, f"Venezia (Mestre) failed: {res.stderr}")
        self.assertIn("TARGET CITY:              VENEZIA", res.stdout.upper())
        self.assertIn("3 listings collected", res.stdout)

    def test_pathological_city_unknown_rejection(self) -> None:
        """--city 'UNKNOWN_CITY' and 'Atlantis' must be cleanly rejected with exit code 2."""
        for bad_city in ["UNKNOWN_CITY", "Atlantis", "Krakow", "Berlin"]:
            with self.subTest(city=bad_city):
                res = run_cli(["--sample", "--city", bad_city], env_overrides=self.default_env)
                self.assertEqual(res.returncode, 2, f"Bad city {bad_city} expected code 2, got {res.returncode}")
                self.assertIn("Invalid city", res.stderr)


class TestEnvironmentVariablePrecedence(BaseChallengerTestCase):
    """Stress testing Vector 2: Environment Variable Precedence and CLI Overrides."""

    def test_seen_listings_path_cli_overrides_env(self) -> None:
        """CLI --seen-file must strictly override SEEN_LISTINGS_PATH environment variable."""
        env_seen = self.sandbox_path / "from_env_seen.json"
        cli_seen = self.sandbox_path / "from_cli_seen.json"

        env = dict(self.default_env)
        env["SEEN_LISTINGS_PATH"] = str(env_seen)

        res = run_cli(
            [
                "--sample", "--mock-ai",
                "--csv-path", str(self.csv_path),
                "--json-path", str(self.json_path),
                "--seen-file", str(cli_seen),
            ],
            env_overrides=env,
        )
        self.assertEqual(res.returncode, 0, f"Failed: {res.stderr}")
        self.assertTrue(cli_seen.exists(), "CLI seen path was not created")
        self.assertFalse(env_seen.exists(), "Env seen path should NOT have been created when CLI flag is given")

    def test_seen_listings_path_env_used_when_no_cli_flag(self) -> None:
        """SEEN_LISTINGS_PATH env var must be used when no CLI flag is provided."""
        env_seen = self.sandbox_path / "only_env_seen.json"
        env = dict(self.default_env)
        env["SEEN_LISTINGS_PATH"] = str(env_seen)

        res = run_cli(
            [
                "--sample", "--mock-ai",
                "--csv-path", str(self.csv_path),
                "--json-path", str(self.json_path),
            ],
            env_overrides=env,
        )
        self.assertEqual(res.returncode, 0, f"Failed: {res.stderr}")
        self.assertTrue(env_seen.exists(), "Env seen path was not created when CLI flag omitted")

    def test_results_csv_path_cli_overrides_env(self) -> None:
        """CLI --output-csv must strictly override RESULTS_CSV_PATH environment variable."""
        env_csv = self.sandbox_path / "env_results.csv"
        cli_csv = self.sandbox_path / "cli_results.csv"

        env = dict(self.default_env)
        env["RESULTS_CSV_PATH"] = str(env_csv)

        res = run_cli(
            [
                "--sample", "--mock-ai",
                "--seen-path", str(self.seen_path),
                "--json-path", str(self.json_path),
                "--output-csv", str(cli_csv),
            ],
            env_overrides=env,
        )
        self.assertEqual(res.returncode, 0, f"Failed: {res.stderr}")
        self.assertTrue(cli_csv.exists(), "CLI csv path was not created")
        self.assertFalse(env_csv.exists(), "Env csv path should NOT have been created")

    def test_results_json_path_cli_overrides_env(self) -> None:
        """CLI --output-json must strictly override RESULTS_JSON_PATH environment variable."""
        env_json = self.sandbox_path / "env_results.json"
        cli_json = self.sandbox_path / "cli_results.json"

        env = dict(self.default_env)
        env["RESULTS_JSON_PATH"] = str(env_json)

        res = run_cli(
            [
                "--sample", "--mock-ai",
                "--seen-path", str(self.seen_path),
                "--csv-path", str(self.csv_path),
                "--output-json", str(cli_json),
            ],
            env_overrides=env,
        )
        self.assertEqual(res.returncode, 0, f"Failed: {res.stderr}")
        self.assertTrue(cli_json.exists(), "CLI json path was not created")
        self.assertFalse(env_json.exists(), "Env json path should NOT have been created")

    def test_no_ai_cli_flag_overrides_mock_ai_env(self) -> None:
        """CLI --no-ai must override MOCK_AI=true in environment, bypassing AI."""
        env = dict(self.default_env)
        env["MOCK_AI"] = "true"

        res = run_cli(
            self.base_args + ["--sample", "--no-ai"],
            env_overrides=env,
        )
        self.assertEqual(res.returncode, 0, f"Failed: {res.stderr}")
        self.assertIn("Skipped (--no-ai)", res.stdout)
        self.assertIn("0 listings analyzed", res.stdout)

        # Inspect generated JSON: AI fields must be null
        with open(self.json_path, "r", encoding="utf-8") as f:
            data = json.load(f)
            self.assertEqual(len(data), 6)
            for item in data:
                self.assertIsNone(item.get("ai"), f"Listing {item.get('id')} has non-null AI when --no-ai passed")

    def test_mock_ai_cli_flag_overrides_mock_ai_false_env(self) -> None:
        """CLI --mock-ai must activate deterministic mock AI even if MOCK_AI=false in environment."""
        env = dict(self.default_env)
        env["MOCK_AI"] = "false"
        env["GEMINI_API_KEY"] = "fake_key_to_simulate_config"

        res = run_cli(
            self.base_args + ["--sample", "--mock-ai"],
            env_overrides=env,
        )
        self.assertEqual(res.returncode, 0, f"Failed: {res.stderr}")
        self.assertIn("Deterministic Mock AI", res.stdout)
        self.assertIn("6 listings analyzed", res.stdout)


class TestDryRunInvariantsAndCacheBehavior(BaseChallengerTestCase):
    """Stress testing Vector 3: Dry-Run Invariants, Filesystem Hashing & Spatial Cache Behavior."""

    def test_dry_run_preserves_existing_target_files_hashes(self) -> None:
        """Existing seen_listings.json, results.csv, results.json must NOT be modified in dry-run."""
        # Pre-seed existing files
        self.seen_path.write_text('{"version": "1.0", "listings": {"warsaw:pre_existing": {}}}', encoding="utf-8")
        self.csv_path.write_text("id,city,title\npre_existing,warsaw,Test\n", encoding="utf-8")
        self.json_path.write_text('[{"id": "pre_existing"}]', encoding="utf-8")

        # Snapshot SHA-256 hashes
        seen_hash_before = compute_file_hash(self.seen_path)
        csv_hash_before = compute_file_hash(self.csv_path)
        json_hash_before = compute_file_hash(self.json_path)

        res = run_cli(
            self.base_args + ["--sample", "--mock-ai", "--dry-run"],
            env_overrides=self.default_env,
        )
        self.assertEqual(res.returncode, 0, f"Dry-run failed: {res.stderr}")

        # Verify exact bit-for-bit file integrity
        self.assertEqual(compute_file_hash(self.seen_path), seen_hash_before, "seen_listings.json was modified during dry run!")
        self.assertEqual(compute_file_hash(self.csv_path), csv_hash_before, "results.csv was modified during dry run!")
        self.assertEqual(compute_file_hash(self.json_path), json_hash_before, "results.json was modified during dry run!")

    def test_dry_run_does_not_create_output_files(self) -> None:
        """When output files do not exist, --dry-run must NOT create them."""
        self.assertFalse(self.seen_path.exists())
        self.assertFalse(self.csv_path.exists())
        self.assertFalse(self.json_path.exists())

        res = run_cli(
            self.base_args + ["--sample", "--mock-ai", "--dry-run"],
            env_overrides=self.default_env,
        )
        self.assertEqual(res.returncode, 0, f"Dry-run failed: {res.stderr}")
        self.assertFalse(self.seen_path.exists(), "seen_listings.json created during dry run")
        self.assertFalse(self.csv_path.exists(), "results.csv created during dry run")
        self.assertFalse(self.json_path.exists(), "results.json created during dry run")

    def test_empirical_finding_spatial_cache_written_during_dry_run(self) -> None:
        """
        Adversarial Observation:
        While seen_listings.json, results.csv, and results.json are strictly guarded by args.dry_run,
        SpatialCache in main.py is instantiated unconditionally with persistent db_path,
        causing SQLite database writes during --dry-run.
        """
        self.assertFalse(self.cache_path.exists())
        res = run_cli(
            self.base_args + ["--sample", "--mock-ai", "--dry-run"],
            env_overrides=self.default_env,
        )
        self.assertEqual(res.returncode, 0, f"Dry-run failed: {res.stderr}")

        # Check whether spatial cache was created
        cache_created = self.cache_path.exists()
        # Document and assert the empirical reality: SpatialCache persists to disk even during dry run
        self.assertTrue(
            cache_created,
            "Empirical observation: SpatialCache unconditionally creates/modifies SQLite DB during dry-run",
        )


class TestProcessExecutionAndSummaryTable(BaseChallengerTestCase):
    """Stress testing Vector 4: Summary Table Output and Exit Codes across Valid Runs."""

    def test_summary_table_exact_structure(self) -> None:
        """Stdout must produce an ASCII summary table with all required headers and 7 stages."""
        res = run_cli(
            self.base_args + ["--sample", "--mock-ai"],
            env_overrides=self.default_env,
        )
        self.assertEqual(res.returncode, 0)
        stdout = res.stdout

        expected_elements = [
            "RentSearch Pipeline Execution Summary",
            "Overall Status:           SUCCESS",
            "Execution Mode:           OFFLINE SAMPLE DATA",
            "Target City:              ALL",
            "STAGE METRICS:",
            "1. Ingestion:             6 listings collected",
            "2. Deduplication:         0 duplicates skipped | 6 new to process",
            "3. Geospatial:            6 listings enriched with commute & hazards",
            "4. Multimodal AI:         6 listings analyzed (Deterministic Mock AI)",
            "5. Local CSV Export:",
            "6. Local JSON Export:",
            "7. Google Sheets Sync:    SKIPPED (0 rows synced)",
        ]

        for elem in expected_elements:
            self.assertIn(elem, stdout, f"Summary table missing expected element: '{elem}'")

    def test_summary_table_on_zero_limit_noop(self) -> None:
        """Limit 0 must produce a valid execution summary with 0 listings processed."""
        res = run_cli(
            self.base_args + ["--sample", "--limit", "0"],
            env_overrides=self.default_env,
        )
        self.assertEqual(res.returncode, 0)
        self.assertIn("0 listings collected", res.stdout)
        self.assertIn("0 new to process", res.stdout)
        self.assertIn("0 listings enriched", res.stdout)
        self.assertIn("0 listings analyzed", res.stdout)
        self.assertIn("SUCCESS", res.stdout)

    def test_all_valid_cli_flag_permutations_exit_code_zero(self) -> None:
        """Exhaustive check that all valid CLI operational modes return exit code 0."""
        valid_combos = [
            ["--sample", "--mock-ai"],
            ["--sample", "--no-ai"],
            ["--sample", "--city", "warsaw", "--mock-ai"],
            ["--sample", "--city", "venezia", "--mock-ai"],
            ["--sample", "--city", "all", "--mock-ai"],
            ["--sample", "--limit", "1", "--mock-ai"],
            ["--sample", "--limit", "0"],
            ["--sample", "--mock-ai", "--dry-run"],
            ["--sample", "--mock-ai", "-v"],
            ["--sample", "--mock-ai", "-d"],
        ]

        for idx, combo in enumerate(valid_combos):
            with self.subTest(combo=combo):
                sub_seen = self.sandbox_path / f"seen_{idx}.json"
                sub_csv = self.sandbox_path / f"res_{idx}.csv"
                sub_json = self.sandbox_path / f"res_{idx}.json"
                args = [
                    "--seen-path", str(sub_seen),
                    "--csv-path", str(sub_csv),
                    "--json-path", str(sub_json),
                ] + combo
                res = run_cli(args, env_overrides=self.default_env)
                self.assertEqual(res.returncode, 0, f"Combo {combo} failed: {res.stderr}")


class TestProcessSignalingAndExceptions(BaseChallengerTestCase):
    """Stress testing Vector 5: KeyboardInterrupt, Unhandled Exceptions, and Exit Codes."""

    def test_keyboard_interrupt_returns_exit_code_130(self) -> None:
        """Simulated SIGINT / KeyboardInterrupt must be caught and return exit code 130."""
        script = (
            "import sys, unittest.mock as mock, main\n"
            "with mock.patch('main.run_pipeline', side_effect=KeyboardInterrupt):\n"
            "    sys.exit(main.main(['--sample']))\n"
        )
        cmd = [PYTHON_EXE, "-c", script]
        res = subprocess.run(cmd, capture_output=True, text=True, cwd=str(PROJECT_ROOT))
        self.assertEqual(res.returncode, 130, f"Expected 130 on KeyboardInterrupt, got {res.returncode}")
        self.assertIn("cancelled by user", res.stdout + res.stderr)

    def test_unhandled_exception_returns_exit_code_1(self) -> None:
        """Unhandled runtime exception in run_pipeline must be caught and return exit code 1."""
        script = (
            "import sys, unittest.mock as mock, main\n"
            "with mock.patch('main.run_pipeline', side_effect=RuntimeError('Fatal catastrophic crash')):\n"
            "    sys.exit(main.main(['--sample']))\n"
        )
        cmd = [PYTHON_EXE, "-c", script]
        res = subprocess.run(cmd, capture_output=True, text=True, cwd=str(PROJECT_ROOT))
        self.assertEqual(res.returncode, 1, f"Expected 1 on Exception, got {res.returncode}")
        self.assertIn("Fatal error during pipeline execution", res.stdout + res.stderr)


class TestSettingsRobustnessAndEdgeCases(BaseChallengerTestCase):
    """Stress testing Vector 6: Settings loading, edge-case YAML, and environment parsing."""

    def test_missing_yaml_falls_back_to_defaults(self) -> None:
        """Missing YAML configuration file must load defaults gracefully without crashing."""
        from src.config.settings import load_settings

        missing_path = self.sandbox_path / "does_not_exist.yaml"
        settings = load_settings(config_file=missing_path, project_root=PROJECT_ROOT)
        self.assertEqual(settings.ai.model_name, "gemini-2.5-flash")
        self.assertEqual(settings.ai.rate_limit_rpm, 14)
        self.assertIn("poland", settings.countries)
        self.assertIn("italy", settings.countries)

    def test_corrupt_yaml_falls_back_to_defaults(self) -> None:
        """Corrupt YAML (invalid syntax) must log warning and fall back to defaults gracefully."""
        from src.config.settings import load_settings

        corrupt_yaml = self.sandbox_path / "corrupt.yaml"
        corrupt_yaml.write_text("invalid_yaml: [unclosed_bracket", encoding="utf-8")

        settings = load_settings(config_file=corrupt_yaml, project_root=PROJECT_ROOT)
        self.assertEqual(settings.ai.model_name, "gemini-2.5-flash")
        self.assertIn("poland", settings.countries)

    def test_directory_as_yaml_falls_back_to_defaults(self) -> None:
        """Passing a directory path as config_file must gracefully fall back to defaults."""
        from src.config.settings import load_settings

        dummy_dir = self.sandbox_path / "some_dir"
        dummy_dir.mkdir()

        settings = load_settings(config_file=dummy_dir, project_root=PROJECT_ROOT)
        self.assertEqual(settings.ai.model_name, "gemini-2.5-flash")

    def test_parse_bool_env_matrix(self) -> None:
        """Matrix testing for parse_bool_env covering all truthy, falsy, and edge inputs."""
        from src.config.settings import parse_bool_env

        truthy_inputs = ["true", "True", "TRUE", "1", "yes", "YES", "y", "t", "on", "ON"]
        for v in truthy_inputs:
            self.assertTrue(parse_bool_env(v, default=False), f"Failed for truthy input '{v}'")

        falsy_inputs = ["false", "False", "FALSE", "0", "no", "NO", "n", "f", "off", "OFF", ""]
        for v in falsy_inputs:
            self.assertFalse(parse_bool_env(v, default=True), f"Failed for falsy input '{v}'")

        # Unknown values fall back to default
        self.assertTrue(parse_bool_env("maybe", default=True))
        self.assertFalse(parse_bool_env("unknown", default=False))
        self.assertTrue(parse_bool_env(None, default=True))
        self.assertFalse(parse_bool_env(None, default=False))

    def test_placeholder_guard_logic(self) -> None:
        """SheetsConfig.is_configured and AIConfig.is_live_available must reject known placeholders."""
        from src.config.settings import AIConfig, SheetsConfig

        # Sheets placeholders
        self.assertFalse(SheetsConfig(webhook_url="").is_configured)
        self.assertFalse(SheetsConfig(webhook_url="   ").is_configured)
        self.assertFalse(SheetsConfig(webhook_url="your_sheets_webhook_here").is_configured)
        self.assertFalse(SheetsConfig(webhook_url="https://script.google.com/macros/s/YOUR_DEPLOYMENT_ID/exec").is_configured)
        self.assertTrue(SheetsConfig(webhook_url="https://script.google.com/macros/s/AKfycbx123/exec").is_configured)

        # AI placeholders
        self.assertFalse(AIConfig(api_key="").is_live_available)
        self.assertFalse(AIConfig(api_key="   ").is_live_available)
        self.assertFalse(AIConfig(api_key="your_gemini_api_key_here").is_live_available)
        self.assertFalse(AIConfig(api_key="replace_me").is_live_available)
        self.assertFalse(AIConfig(api_key="valid_key", mock_ai=True).is_live_available)
        self.assertTrue(AIConfig(api_key="AIzaSyTestValidKey123", mock_ai=False).is_live_available)


if __name__ == "__main__":
    unittest.main()
