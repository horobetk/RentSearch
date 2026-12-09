"""
Tests for UserPreferences model and PreferencesManager.
Verifies pre-filtering logic (budget & city checks) to safeguard Gemini API free quota,
as well as persistence to data/user_preferences.json.
"""

import json
import tempfile
import unittest
from pathlib import Path

from src.config.user_preferences import PreferencesManager, UserPreferences


class TestUserPreferences(unittest.TestCase):
    """Test suite for UserPreferences business logic and filters."""

    def test_default_values(self):
        prefs = UserPreferences(chat_id="12345")
        self.assertEqual(prefs.chat_id, "12345")
        self.assertEqual(prefs.city, "warsaw")
        self.assertEqual(prefs.country, "poland")
        self.assertEqual(prefs.max_price, 5000.0)
        self.assertEqual(prefs.currency, "PLN")
        self.assertEqual(prefs.schedule_interval_hours, 2)
        self.assertEqual(prefs.get_schedule_desc(), "Каждые 2 часа")

    def test_schedule_descriptions(self):
        prefs = UserPreferences(chat_id="12345")
        prefs.schedule_interval_hours = 0
        self.assertIn("ручной", prefs.get_schedule_desc().lower())

        prefs.schedule_interval_hours = 1
        self.assertIn("1 час", prefs.get_schedule_desc().lower())

        prefs.schedule_interval_hours = 4
        self.assertIn("4 часа", prefs.get_schedule_desc().lower())

        prefs.schedule_interval_hours = 24
        self.assertIn("сутки", prefs.get_schedule_desc().lower())

    def test_pre_filter_price_within_budget(self):
        prefs = UserPreferences(chat_id="12345", max_price=4000.0, city="warsaw")
        listing = {"city": "Warszawa", "price_pln": 3500.0}
        self.assertTrue(prefs.matches_pre_filter(listing))

    def test_pre_filter_price_within_15_percent_margin(self):
        prefs = UserPreferences(chat_id="12345", max_price=4000.0, city="warsaw")
        listing = {"city": "Warszawa", "price_pln": 4400.0}  # 10% above budget
        self.assertTrue(prefs.matches_pre_filter(listing))

    def test_pre_filter_price_exceeding_budget(self):
        prefs = UserPreferences(chat_id="12345", max_price=4000.0, city="warsaw")
        listing = {"city": "Warszawa", "price_pln": 5200.0}  # 30% above budget
        self.assertFalse(prefs.matches_pre_filter(listing))

    def test_pre_filter_city_mismatch(self):
        prefs = UserPreferences(chat_id="12345", max_price=4000.0, city="warsaw")
        listing = {"city": "Krakow", "price_pln": 3000.0}
        self.assertFalse(prefs.matches_pre_filter(listing))


class TestPreferencesManager(unittest.TestCase):
    """Test suite for PreferencesManager disk persistence."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.storage_path = Path(self.temp_dir.name) / "user_preferences.json"
        self.manager = PreferencesManager(storage_path=self.storage_path)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_get_or_create_user(self):
        prefs = self.manager.get_user_preferences("99999", default_username="testuser")
        self.assertEqual(prefs.chat_id, "99999")
        self.assertEqual(prefs.username, "testuser")
        self.assertTrue(self.storage_path.exists())

    def test_update_and_reload_user(self):
        prefs = self.manager.get_user_preferences("99999")
        prefs.max_price = 7500.0
        prefs.city = "venezia"
        prefs.schedule_interval_hours = 4
        self.manager.save_user_preferences(prefs)

        # Reload with new instance
        new_mgr = PreferencesManager(storage_path=self.storage_path)
        reloaded = new_mgr.get_user_preferences("99999")
        self.assertEqual(reloaded.max_price, 7500.0)
        self.assertEqual(reloaded.city, "venezia")
        self.assertEqual(reloaded.schedule_interval_hours, 4)


if __name__ == "__main__":
    unittest.main()

