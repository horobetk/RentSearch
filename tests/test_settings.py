"""
Unit tests for unified configuration management and settings loader (tests/test_settings.py).
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from src.config.settings import (
    PLACEHOLDER_STRINGS,
    Settings,
    ensure_directories,
    find_project_root,
    get_settings,
    load_settings,
    parse_bool_env,
)


class TestSettings(unittest.TestCase):
    """Test suite for Settings, path resolution, and environment variable overrides."""

    def setUp(self) -> None:
        self.orig_env = os.environ.copy()
        # Clear any settings-affecting environment variables
        for k in [
            "GEMINI_API_KEY",
            "MOCK_AI",
            "GEMINI_MODEL",
            "GOOGLE_SHEETS_WEBHOOK_URL",
            "SEEN_LISTINGS_PATH",
            "RESULTS_CSV_PATH",
            "RESULTS_JSON_PATH",
            "SPATIAL_CACHE_PATH",
            "RENTSEARCH_DATA_DIR",
            "STORAGE_DIR",
            "DATA_DIR",
            "RENTSEARCH_ROOT",
        ]:
            os.environ.pop(k, None)

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self.orig_env)

    def test_default_settings_load(self) -> None:
        """Verifies default settings load and populate all models."""
        settings = load_settings(config_file=Path("non_existent_file.yaml"))
        self.assertIsInstance(settings, Settings)
        self.assertIn("poland", settings.countries)
        self.assertIn("italy", settings.countries)
        self.assertEqual(settings.countries["poland"].city, "Warszawa")
        self.assertEqual(settings.countries["italy"].city, "Venezia (Mestre)")
        self.assertEqual(settings.countries["poland"].currency, "PLN")
        self.assertEqual(settings.countries["italy"].currency, "EUR")
        self.assertEqual(settings.ai.model_name, "gemini-2.5-flash")
        self.assertFalse(settings.ai.mock_ai)

    def test_parse_bool_env(self) -> None:
        """Verifies boolean parsing from strings."""
        self.assertTrue(parse_bool_env("true"))
        self.assertTrue(parse_bool_env("True"))
        self.assertTrue(parse_bool_env("1"))
        self.assertTrue(parse_bool_env("yes"))
        self.assertTrue(parse_bool_env("on"))
        self.assertFalse(parse_bool_env("false"))
        self.assertFalse(parse_bool_env("0"))
        self.assertFalse(parse_bool_env("no"))
        self.assertFalse(parse_bool_env("off"))
        self.assertFalse(parse_bool_env(""))
        self.assertFalse(parse_bool_env(None, default=False))
        self.assertTrue(parse_bool_env(None, default=True))

    def test_env_overrides(self) -> None:
        """Verifies process environment variables take precedence over defaults and YAML."""
        os.environ["GEMINI_API_KEY"] = "test-secret-key-123"
        os.environ["MOCK_AI"] = "true"
        os.environ["GEMINI_MODEL"] = "gemini-ultra-test"
        os.environ["GOOGLE_SHEETS_WEBHOOK_URL"] = "https://script.google.com/macros/s/test/exec"
        os.environ["SEEN_LISTINGS_PATH"] = "custom/seen.json"
        os.environ["RESULTS_CSV_PATH"] = "custom/results.csv"
        os.environ["RESULTS_JSON_PATH"] = "custom/results.json"
        os.environ["SPATIAL_CACHE_PATH"] = "custom/cache.db"

        settings = load_settings(config_file=Path("non_existent.yaml"))

        self.assertEqual(settings.ai.api_key, "test-secret-key-123")
        self.assertTrue(settings.ai.mock_ai)
        self.assertEqual(settings.ai.model_name, "gemini-ultra-test")
        self.assertEqual(settings.sheets.webhook_url, "https://script.google.com/macros/s/test/exec")
        self.assertTrue(str(settings.general.seen_listings_file).endswith("custom/seen.json".replace("/", os.sep)))
        self.assertTrue(str(settings.general.results_csv).endswith("custom/results.csv".replace("/", os.sep)))
        self.assertTrue(str(settings.general.results_json).endswith("custom/results.json".replace("/", os.sep)))
        self.assertTrue(str(settings.general.spatial_cache_db).endswith("custom/cache.db".replace("/", os.sep)))

    def test_path_resolution_to_project_root(self) -> None:
        """Verifies relative paths are resolved to absolute paths anchored to project_root."""
        root = find_project_root()
        settings = load_settings()
        self.assertTrue(settings.general.storage_dir.is_absolute())
        self.assertTrue(settings.general.seen_listings_file.is_absolute())
        self.assertTrue(settings.general.results_csv.is_absolute())
        self.assertTrue(settings.general.results_json.is_absolute())
        self.assertTrue(str(settings.general.storage_dir).startswith(str(root)))

    def test_ai_and_sheets_property_flags(self) -> None:
        """Verifies is_live_available and is_configured logic."""
        # Unconfigured AI
        settings = load_settings()
        settings.ai.api_key = ""
        self.assertFalse(settings.ai.is_live_available)
        settings.ai.api_key = "your_gemini_api_key_here"
        self.assertFalse(settings.ai.is_live_available)

        # Configured AI
        settings.ai.api_key = "valid-api-key"
        settings.ai.mock_ai = False
        self.assertTrue(settings.ai.is_live_available)

        # Mock AI overrides live availability
        settings.ai.mock_ai = True
        self.assertFalse(settings.ai.is_live_available)

        # Unconfigured Sheets
        settings.sheets.webhook_url = ""
        self.assertFalse(settings.sheets.is_configured)
        settings.sheets.webhook_url = "your_sheets_webhook_here"
        self.assertFalse(settings.sheets.is_configured)

        # Configured Sheets
        settings.sheets.webhook_url = "https://script.google.com/macros/s/ABC/exec"
        self.assertTrue(settings.sheets.is_configured)

    def test_ensure_directories(self) -> None:
        """Verifies ensure_directories creates required directories and verifies write permissions."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            settings = load_settings()
            settings.project_root = tmp_path
            settings.general.storage_dir = tmp_path / "test_data"
            settings.general.cache_dir = tmp_path / "test_data" / "cache"
            settings.general.logs_dir = tmp_path / "test_logs"
            settings.general.seen_listings_file = tmp_path / "test_data" / "seen.json"
            settings.general.results_csv = tmp_path / "test_data" / "out.csv"
            settings.general.results_json = tmp_path / "test_data" / "out.json"
            settings.general.spatial_cache_db = tmp_path / "test_data" / "cache" / "cache.db"

            ensured = ensure_directories(settings)
            self.assertTrue(settings.general.storage_dir.exists())
            self.assertTrue(settings.general.cache_dir.exists())
            self.assertTrue(settings.general.logs_dir.exists())
            self.assertGreaterEqual(len(ensured), 3)

    def test_singleton_get_settings(self) -> None:
        """Verifies get_settings caching and reload support."""
        s1 = get_settings(reload=True)
        s2 = get_settings()
        self.assertIs(s1, s2)
        s3 = get_settings(reload=True)
        self.assertIsNot(s1, s3)


if __name__ == "__main__":
    unittest.main()
