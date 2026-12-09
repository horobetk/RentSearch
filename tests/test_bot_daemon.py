"""
Tests for BotDaemon and Telegram Bot interaction handlers.
Verifies command dispatch (/start, /wishlist, /settings, /status, /check_now),
immediate callback query responses, step-by-step in-place onboarding wizard,
custom commute destination parsing, and card action state transitions in SQLite.
"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from src.config.user_preferences import PreferencesManager
from src.models.listing import RentalListing
from src.storage.listing_db import ListingDatabase
from src.telegram.bot_client import TelegramBotClient
from src.telegram.bot_daemon import BotDaemon, parse_lat_lon


class TestBotDaemon(unittest.TestCase):
    """Test suite for BotDaemon logic with mocked Telegram network client and SQLite db."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.prefs_path = Path(self.temp_dir.name) / "user_preferences.json"
        self.prefs_mgr = PreferencesManager(storage_path=self.prefs_path)

        self.mock_client = MagicMock(spec=TelegramBotClient)
        self.mock_client.bot_token = "mock_token"
        self.mock_client._api_call.return_value = {"ok": True, "result": {"message_id": 100}}
        self.mock_client.edit_message_text.return_value = {"ok": True, "result": True}
        self.mock_client.edit_message_caption.return_value = {"ok": True, "result": True}
        self.mock_client.answer_callback_query.return_value = {"ok": True, "result": True}
        self.mock_client.format_wishlist_messages.return_value = ["❤️ <b>Ваш список избранных квартир:</b>\n1. Mieszkanie"]

        self.mock_listing_db = MagicMock()

        self.daemon = BotDaemon(
            bot_client=self.mock_client,
            prefs_mgr=self.prefs_mgr,
            webapp_url="https://app.rentsearch.local",
            poll_timeout=1,
            listing_db=self.mock_listing_db,
        )

    def tearDown(self):
        self.daemon.stop()
        self.temp_dir.cleanup()

    def test_handle_start_creates_user_and_starts_onboarding_wizard(self):
        """Test R2.2: /start starts step 1 of onboarding."""
        self.daemon.handle_start("12345", username="tester")
        prefs = self.prefs_mgr.get_user_preferences("12345")
        self.assertEqual(prefs.chat_id, "12345")
        self.assertEqual(prefs.onboarding_step, "step_city")

        self.mock_client._api_call.assert_called()
        call_args = self.mock_client._api_call.call_args[0]
        self.assertEqual(call_args[0], "sendMessage")
        payload = call_args[1]
        self.assertEqual(payload["chat_id"], "12345")
        self.assertIn("Шаг 1 из 4", payload["text"])
        self.assertIn("reply_markup", payload)

    def test_onboarding_wizard_step_by_step_in_place_warsaw(self):
        """Test R2.2 & R2.3: In-place onboarding sequence for Warsaw."""
        chat_id = "12345"
        self.daemon.handle_start(chat_id, username="tester")

        # Step 1 -> Step 2: User clicks Warsaw
        query_city = {
            "id": "q_city",
            "data": "onboard:city:warsaw",
            "message": {"chat": {"id": int(chat_id)}, "message_id": 101},
        }
        self.daemon.handle_callback_query(query_city)
        prefs = self.prefs_mgr.get_user_preferences(chat_id)
        self.assertEqual(prefs.city, "warsaw")
        self.assertEqual(prefs.country, "poland")
        self.assertEqual(prefs.currency, "PLN")
        self.assertEqual(prefs.onboarding_step, "step_budget")
        # Check message was edited in-place
        self.mock_client.edit_message_text.assert_called()
        last_args = self.mock_client.edit_message_text.call_args
        last_text = last_args[0][2] if len(last_args[0]) > 2 else last_args[1].get("text", "")
        self.assertIn("Шаг 2 из 4", last_text)

        # Step 2 -> Step 3: User clicks budget 5000 PLN
        query_budget = {
            "id": "q_budget",
            "data": "onboard:budget:5000",
            "message": {"chat": {"id": int(chat_id)}, "message_id": 101},
        }
        self.daemon.handle_callback_query(query_budget)
        prefs = self.prefs_mgr.get_user_preferences(chat_id)
        self.assertEqual(prefs.max_price, 5000.0)
        self.assertEqual(prefs.onboarding_step, "step_dest")
        last_args = self.mock_client.edit_message_text.call_args
        last_text = last_args[0][2] if len(last_args[0]) > 2 else last_args[1].get("text", "")
        self.assertIn("Шаг 3 из 4", last_text)

        # Step 3 -> Step 4: User clicks landmark PKiN
        query_dest = {
            "id": "q_dest",
            "data": "onboard:dest:pkin",
            "message": {"chat": {"id": int(chat_id)}, "message_id": 101},
        }
        self.daemon.handle_callback_query(query_dest)
        prefs = self.prefs_mgr.get_user_preferences(chat_id)
        self.assertEqual(prefs.commute_target_name, "Centrum PKiN")
        self.assertAlmostEqual(prefs.commute_target_lat, 52.2318, places=3)
        self.assertAlmostEqual(prefs.commute_target_lon, 21.0060, places=3)
        self.assertEqual(prefs.onboarding_step, "step_sched")
        last_args = self.mock_client.edit_message_text.call_args
        last_text = last_args[0][2] if len(last_args[0]) > 2 else last_args[1].get("text", "")
        self.assertIn("Шаг 4 из 4", last_text)

        # Step 4 -> Complete: User clicks schedule every 2 hours
        query_sched = {
            "id": "q_sched",
            "data": "onboard:sched:2",
            "message": {"chat": {"id": int(chat_id)}, "message_id": 101},
        }
        self.daemon.handle_callback_query(query_sched)
        prefs = self.prefs_mgr.get_user_preferences(chat_id)
        self.assertEqual(prefs.schedule_interval_hours, 2)
        self.assertTrue(prefs.is_onboarded)
        self.assertEqual(prefs.onboarding_step, "completed")
        last_args = self.mock_client.edit_message_text.call_args
        last_text = last_args[0][2] if len(last_args[0]) > 2 else last_args[1].get("text", "")
        self.assertIn("Настройка поиска успешно завершена", last_text)

    def test_onboarding_wizard_step_by_step_in_place_venice(self):
        """Test R2.2 & R2.3: In-place onboarding sequence for Venice."""
        chat_id = "54321"
        self.daemon.handle_start(chat_id, username="venice_user")

        # Step 1: Venice
        self.daemon.handle_callback_query({
            "id": "q_v_city",
            "data": "onboard:city:venezia",
            "message": {"chat": {"id": int(chat_id)}, "message_id": 201},
        })
        prefs = self.prefs_mgr.get_user_preferences(chat_id)
        self.assertEqual(prefs.city, "venezia")
        self.assertEqual(prefs.currency, "EUR")

        # Step 2: Budget 1200 EUR
        self.daemon.handle_callback_query({
            "id": "q_v_budget",
            "data": "onboard:budget:1200",
            "message": {"chat": {"id": int(chat_id)}, "message_id": 201},
        })
        prefs = self.prefs_mgr.get_user_preferences(chat_id)
        self.assertEqual(prefs.max_price, 1200.0)

        # Step 3: Destination Mestre Piazza Ferretto
        self.daemon.handle_callback_query({
            "id": "q_v_dest",
            "data": "onboard:dest:ferretto",
            "message": {"chat": {"id": int(chat_id)}, "message_id": 201},
        })
        prefs = self.prefs_mgr.get_user_preferences(chat_id)
        self.assertEqual(prefs.commute_target_name, "Mestre Piazza Ferretto")
        self.assertAlmostEqual(prefs.commute_target_lat, 45.4938, places=3)

        # Step 4: Schedule every 4 hours
        self.daemon.handle_callback_query({
            "id": "q_v_sched",
            "data": "onboard:sched:4",
            "message": {"chat": {"id": int(chat_id)}, "message_id": 201},
        })
        prefs = self.prefs_mgr.get_user_preferences(chat_id)
        self.assertEqual(prefs.schedule_interval_hours, 4)
        self.assertTrue(prefs.is_onboarded)

    def test_onboarding_custom_commute_destination_input(self):
        """Test R2.3: Custom commute destination input parsing and preference storage."""
        chat_id = "998877"
        self.daemon.handle_start(chat_id)

        # Click custom destination
        self.daemon.handle_callback_query({
            "id": "q_cust",
            "data": "onboard:dest:custom",
            "message": {"chat": {"id": int(chat_id)}, "message_id": 301},
        })
        prefs = self.prefs_mgr.get_user_preferences(chat_id)
        self.assertEqual(prefs.onboarding_step, "awaiting_custom_dest")

        # User sends coordinates as text
        self.daemon.handle_custom_dest_input(chat_id, "52.2350, 20.9900")
        prefs = self.prefs_mgr.get_user_preferences(chat_id)
        self.assertAlmostEqual(prefs.commute_target_lat, 52.2350, places=4)
        self.assertAlmostEqual(prefs.commute_target_lon, 20.9900, places=4)
        self.assertEqual(prefs.onboarding_step, "step_sched")

    def test_parse_lat_lon_utility(self):
        """Test coordinate parsing helper with valid and invalid values."""
        self.assertEqual(parse_lat_lon("52.2318, 21.0060"), (52.2318, 21.0060))
        self.assertEqual(parse_lat_lon("45.4380 12.3189"), (45.4380, 12.3189))
        self.assertIsNone(parse_lat_lon("ul. Marszalkowska 100"))
        self.assertIsNone(parse_lat_lon("invalid coordinates"))

    def test_immediate_callback_query_acknowledgment(self):
        """Test R2.1: answerCallbackQuery is called immediately on every button click."""
        query = {
            "id": "btn_click_123",
            "data": "cmd:status",
            "message": {"chat": {"id": 12345}},
        }
        self.daemon.handle_callback_query(query)
        self.mock_client.answer_callback_query.assert_called_with("btn_click_123")

    def test_card_action_favorite_callback(self):
        """Test R5.1: fav:<id> marks listing as wishlist in SQLite and acknowledges query."""
        query = {
            "id": "fav_click_01",
            "data": "fav:sample_listing_99",
            "message": {"chat": {"id": 12345}},
        }
        self.daemon.handle_callback_query(query)

        # Verified SQLite decision recorded
        self.mock_listing_db.set_decision.assert_called_once_with(
            "sample_listing_99", "12345", "wishlist"
        )
        # Verified callback answered with toast
        self.mock_client.answer_callback_query.assert_called_with(
            "fav_click_01", text="❤️ Добавлено в избранное!", show_alert=False
        )

    def test_card_action_pass_callback_archives_and_dismisses_card(self):
        """Test R5.1 & R5.2: pass:<id> transitions to archived in SQLite and dismisses message."""
        query = {
            "id": "pass_click_01",
            "data": "pass:sample_listing_99",
            "message": {
                "chat": {"id": 12345},
                "message_id": 444,
                "caption": "Photo card caption",
            },
        }
        self.daemon.handle_callback_query(query)

        # Verified SQLite decision recorded
        self.mock_listing_db.set_decision.assert_called_once_with(
            "sample_listing_99", "12345", "archived"
        )
        # Verified callback answered with toast
        self.mock_client.answer_callback_query.assert_called_with(
            "pass_click_01", text="👎 Объявление скрыто в архив", show_alert=False
        )
        # Verified card message dismissed in-place
        self.mock_client.edit_message_caption.assert_called_once()
        call_args = self.mock_client.edit_message_caption.call_args
        chat_val = call_args[1].get("chat_id") if "chat_id" in call_args[1] else call_args[0][0]
        msg_id_val = call_args[1].get("message_id") if "message_id" in call_args[1] else call_args[0][1]
        caption_val = call_args[1].get("caption") if "caption" in call_args[1] else call_args[0][2]
        markup_val = call_args[1].get("reply_markup") if "reply_markup" in call_args[1] else (call_args[0][3] if len(call_args[0]) > 3 else None)

        self.assertEqual(chat_val, "12345")
        self.assertEqual(msg_id_val, 444)
        self.assertIn("скрыто в архив", caption_val.lower())
        self.assertIsNone(markup_val)

    def test_handle_wishlist_empty(self):
        """Test R4.1: /wishlist returns guidance message when empty."""
        self.mock_listing_db.get_wishlist.return_value = []
        self.daemon.handle_wishlist("12345")

        self.mock_client._api_call.assert_called()
        call_args = self.mock_client._api_call.call_args[0]
        self.assertIn("список избранного пуст", call_args[1]["text"])

    def test_handle_wishlist_with_items(self):
        """Test R4.1: /wishlist formats and returns saved apartments."""
        self.mock_listing_db.get_wishlist.return_value = [
            {"id": "fav_01", "title": "Apartment 1", "price_pln": 4000.0}
        ]
        self.daemon.handle_wishlist("12345")

        self.mock_client.format_wishlist_messages.assert_called_once()
        call_args = self.mock_client._api_call.call_args[0]
        self.assertIn("Ваш список избранных квартир:", call_args[1]["text"])

    def test_handle_settings_displays_current_config(self):
        prefs = self.prefs_mgr.get_user_preferences("12345")
        prefs.max_price = 4500.0
        prefs.schedule_interval_hours = 4
        self.prefs_mgr.save_user_preferences(prefs)

        self.daemon.handle_settings("12345")
        call_args = self.mock_client._api_call.call_args[0]
        payload = call_args[1]
        self.assertIn("4,500 PLN", payload["text"])
        self.assertIn("Каждые 4 часа", payload["text"])

    def test_handle_status_displays_free_quota_protection(self):
        prefs = self.prefs_mgr.get_user_preferences("12345")
        prefs.daily_ai_calls = 10
        self.prefs_mgr.save_user_preferences(prefs)

        self.daemon.handle_status("12345")
        call_args = self.mock_client._api_call.call_args[0]
        payload = call_args[1]
        self.assertIn("10</b> / 1500 RPD", payload["text"])
        self.assertIn("1490", payload["text"])

    def test_handle_webapp_data_saves_new_preferences(self):
        webapp_json = json.dumps({
            "action": "save_settings",
            "city": "venezia",
            "country": "italy",
            "currency": "EUR",
            "min_price": 500,
            "max_price": 1400,
            "max_commute_min": 25,
            "max_supermarket_walk_min": 7,
            "pets_required": True,
            "schedule_interval_hours": 1,
            "tenant_name": "Alexander",
            "people_count": 2,
            "move_in_date": "Next month"
        })

        self.daemon.handle_webapp_data("12345", webapp_json)
        updated = self.prefs_mgr.get_user_preferences("12345")

        self.assertEqual(updated.city, "venezia")
        self.assertEqual(updated.currency, "EUR")
        self.assertEqual(updated.max_price, 1400.0)
        self.assertEqual(updated.schedule_interval_hours, 1)
        self.assertEqual(updated.tenant_name, "Alexander")
        self.assertEqual(updated.people_count, 2)
        self.assertTrue(updated.pets_required)

    def test_default_listing_db_instantiation(self):
        """Test Reviewer 1: BotDaemon instantiates a real ListingDatabase by default."""
        daemon = BotDaemon(bot_client=self.mock_client, db_path=":memory:")
        self.assertIsNotNone(daemon.listing_db)
        self.assertIsInstance(daemon.listing_db, ListingDatabase)
        if daemon.listing_db and daemon.listing_db._conn:
            daemon.listing_db._conn.close()

    def test_unmocked_real_sqlite_persistence_wishlist_and_archive(self):
        """Test Reviewer 1 & Acceptance Criteria: Real SQLite persistence for fav: and pass: and /wishlist without mocks."""
        db_file = Path(self.temp_dir.name) / "test_real.db"
        real_db = ListingDatabase(db_path=str(db_file))
        try:
            listing_1 = RentalListing(
                id="flat_fav_01",
                source="otodom",
                country="Poland",
                city="Warsaw",
                title="Apartament Złota 44",
                price_pln=6000.0,
                area_sqm=65.0,
                rooms=2,
                latitude=52.2318,
                longitude=21.0060,
                description="Luksusowy apartament w centrum.",
                url="https://otodom.pl/offer/zlota44",
            )
            listing_2 = RentalListing(
                id="flat_pass_02",
                source="olx",
                country="Poland",
                city="Warsaw",
                title="Kawalerka Praga",
                price_pln=2500.0,
                area_sqm=30.0,
                rooms=1,
                latitude=52.2500,
                longitude=21.0300,
                description="Przytulna kawalerka na Pradze.",
                url="https://olx.pl/offer/praga",
            )
            real_db.upsert_listing(listing_1)
            real_db.upsert_listing(listing_2)

            # Create daemon with genuine ListingDatabase
            real_daemon = BotDaemon(
                bot_client=self.mock_client,
                prefs_mgr=self.prefs_mgr,
                listing_db=real_db,
            )

            chat_id = "555123"

            # 1. Dispatch fav: callback
            query_fav = {
                "id": "q_fav_1",
                "data": "fav:otodom:flat_fav_01",
                "message": {"chat": {"id": int(chat_id)}, "message_id": 201},
            }
            real_daemon.handle_callback_query(query_fav)

            # Assert directly in SQLite
            saved_listing_1 = real_db.get_listing("otodom:flat_fav_01")
            self.assertIsNotNone(saved_listing_1)
            self.assertEqual(saved_listing_1["state"], "wishlist")
            self.assertTrue(real_db.is_excluded("otodom:flat_fav_01"))

            # 2. Dispatch pass: callback
            query_pass = {
                "id": "q_pass_2",
                "data": "pass:olx:flat_pass_02",
                "message": {"chat": {"id": int(chat_id)}, "message_id": 202, "photo": [{"file_id": "p1"}]},
            }
            real_daemon.handle_callback_query(query_pass)

            # Assert directly in SQLite
            saved_listing_2 = real_db.get_listing("olx:flat_pass_02")
            self.assertIsNotNone(saved_listing_2)
            self.assertEqual(saved_listing_2["state"], "archived")
            self.assertTrue(real_db.is_excluded("olx:flat_pass_02"))

            # 3. Call /wishlist and assert real items are read from SQLite
            real_daemon.handle_wishlist(chat_id)
            self.mock_client.format_wishlist_messages.assert_called()
            passed_items = self.mock_client.format_wishlist_messages.call_args[0][0]
            self.assertEqual(len(passed_items), 1)
            self.assertEqual(passed_items[0]["composite_id"], "otodom:flat_fav_01")
        finally:
            if real_db._conn:
                real_db._conn.close()

    def test_callback_query_with_none_message(self):
        """Test Challenger 1: Query with message: None doesn't raise AttributeError and answers callback."""
        query_none = {
            "id": "q_none_msg",
            "data": "fav:flat_none",
            "message": None,
        }
        try:
            self.daemon.handle_callback_query(query_none)
        except AttributeError as e:
            self.fail(f"handle_callback_query raised AttributeError on message=None: {e}")
        self.mock_client.answer_callback_query.assert_called_with(
            "q_none_msg", text="❤️ Добавлено в избранное!", show_alert=False
        )

    def test_callback_query_value_error_protection(self):
        """Test Challenger 2: Invalid non-numeric callback data does not crash daemon."""
        chat_id = "12345"
        # Test non-numeric budget
        query_bad_budget = {
            "id": "q_bad_b",
            "data": "onboard:budget:nan_val",
            "message": {"chat": {"id": int(chat_id)}, "message_id": 301},
        }
        self.daemon.handle_callback_query(query_bad_budget)

        # Test non-numeric onboarding sched
        query_bad_sched = {
            "id": "q_bad_s",
            "data": "onboard:sched:nan_sched",
            "message": {"chat": {"id": int(chat_id)}, "message_id": 302},
        }
        self.daemon.handle_callback_query(query_bad_sched)

        # Test non-numeric settings sched
        query_bad_sched2 = {
            "id": "q_bad_s2",
            "data": "sched:not_an_int",
            "message": {"chat": {"id": int(chat_id)}, "message_id": 303},
        }
        self.daemon.handle_callback_query(query_bad_sched2)

    def test_onboarding_custom_dest_html_escaping(self):
        """Test Challenger 2: Custom destination text with HTML entities is safely escaped."""
        chat_id = "98765"
        adversarial_input = 'ul. Marszałkowska <100> & Al. "Solidarności"'
        self.daemon.handle_custom_dest_input(chat_id, adversarial_input)

        sent_call = self.mock_client._api_call.call_args[0]
        sent_payload = sent_call[1]
        sent_text = sent_payload["text"]

        self.assertNotIn("<100>", sent_text)
        self.assertIn("&lt;100&gt;", sent_text)
        self.assertIn("&amp;", sent_text)

        # Complete onboarding step and assert completion text also escapes destination
        query_sched = {
            "id": "q_sched_end",
            "data": "onboard:sched:4",
            "message": {"chat": {"id": int(chat_id)}, "message_id": 401},
        }
        self.daemon.handle_callback_query(query_sched)
        self.mock_client.edit_message_text.assert_called()
        completed_text = self.mock_client.edit_message_text.call_args[0][2]
        self.assertNotIn("<100>", completed_text)
        self.assertIn("&lt;100&gt;", completed_text)

    def test_pass_dismissal_media_vs_text_dispatch(self):
        """Test Reviewer 1 & Challenger 1: Dismissal checks media vs text message type."""
        chat_id = "12345"
        # 1. Photo card -> edit_message_caption
        query_media = {
            "id": "q_media",
            "data": "pass:flat_media",
            "message": {
                "chat": {"id": int(chat_id)},
                "message_id": 501,
                "photo": [{"file_id": "file_123"}],
                "caption": "Photo card caption",
            },
        }
        self.mock_client.edit_message_caption.reset_mock()
        self.mock_client.edit_message_text.reset_mock()
        self.daemon.handle_callback_query(query_media)
        self.mock_client.edit_message_caption.assert_called_once()
        self.mock_client.edit_message_text.assert_not_called()

        # 2. Text-only card -> edit_message_text directly
        query_text = {
            "id": "q_text",
            "data": "pass:flat_text",
            "message": {
                "chat": {"id": int(chat_id)},
                "message_id": 502,
                "text": "Text-only card message",
            },
        }
        self.mock_client.edit_message_caption.reset_mock()
        self.mock_client.edit_message_text.reset_mock()
        self.daemon.handle_callback_query(query_text)
        self.mock_client.edit_message_caption.assert_not_called()
        self.mock_client.edit_message_text.assert_called_once()


if __name__ == "__main__":
    unittest.main()
