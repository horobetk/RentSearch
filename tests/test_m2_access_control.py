"""
Milestone 2 Automated Test Suite: Access Whitelist & Google Sheets Admin Sync.
Tests comprehensive authorization gatekeeping (pending, active, banned), Google Sheets
push/pull synchronization, offline resilience, and scheduler protection.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Dict, Optional
from unittest.mock import MagicMock, patch

from src.config.user_preferences import PreferencesManager
from src.export.mock_webhook_server import MockWebhookServer
from src.export.sheets_client import SheetsClient
from src.storage.listing_db import ListingDatabase
from src.telegram.bot_client import TelegramBotClient
from src.telegram.bot_daemon import (
    MSG_ACCESS_DENIED,
    MSG_ACTIVATED,
    MSG_PENDING_APPROVAL,
    BotDaemon,
)


def make_message_update(
    chat_id: str,
    text: str,
    username: Optional[str] = None,
    update_id: int = 1,
    web_app_data: Optional[str] = None,
) -> Dict[str, Any]:
    """Builds a standardized Telegram message update dictionary."""
    cid_int = int(chat_id) if str(chat_id).lstrip("-").isdigit() else 12345
    msg_dict: Dict[str, Any] = {
        "message_id": update_id * 10,
        "from": {"id": cid_int, "is_bot": False, "first_name": "TestUser"},
        "chat": {"id": cid_int, "type": "private"},
        "text": text,
    }
    if username:
        msg_dict["from"]["username"] = username
    if web_app_data:
        msg_dict["web_app_data"] = {"data": web_app_data}
    return {"update_id": update_id, "message": msg_dict}


def make_callback_update(
    chat_id: str,
    callback_data: str,
    query_id: str = "cb_query_101",
    update_id: int = 2,
    message_id: int = 201,
    username: Optional[str] = None,
) -> Dict[str, Any]:
    """Builds a standardized Telegram callback_query update dictionary."""
    cid_int = int(chat_id) if str(chat_id).lstrip("-").isdigit() else 12345
    cb_dict: Dict[str, Any] = {
        "id": query_id,
        "from": {"id": cid_int, "is_bot": False, "first_name": "TestUser"},
        "message": {
            "message_id": message_id,
            "chat": {"id": cid_int, "type": "private"},
            "text": "Card / wizard text",
        },
        "data": callback_data,
    }
    if username:
        cb_dict["from"]["username"] = username
    return {"update_id": update_id, "callback_query": cb_dict}


class BaseAccessControlTestCase(unittest.TestCase):
    """Base test case initializing temporary database, mock bot client, and preferences."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp(prefix="rentsearch_test_m2_")
        self.db_path = os.path.join(self.temp_dir, "test_access.db")
        self.listing_db = ListingDatabase(db_path=self.db_path)

        self.prefs_file = Path(self.temp_dir) / "prefs.json"
        self.prefs_mgr = PreferencesManager(storage_path=self.prefs_file)

        self.mock_client = MagicMock(spec=TelegramBotClient)
        self.mock_client.bot_token = "mock_test_token"
        self.mock_client._api_call.return_value = {"ok": True, "result": {"message_id": 100}}
        self.mock_client.edit_message_text.return_value = {"ok": True, "result": True}
        self.mock_client.edit_message_caption.return_value = {"ok": True, "result": True}
        self.mock_client.answer_callback_query.return_value = {"ok": True, "result": True}
        self.mock_client.format_wishlist_messages.return_value = ["❤️ <b>Ваш список избранных квартир:</b>"]

        self.mock_sheets = MagicMock(spec=SheetsClient)
        self.mock_sheets.is_configured.return_value = True
        self.mock_sheets.is_valid_url.return_value = True
        self.mock_sheets.register_user.return_value = True
        self.mock_sheets.update_user_request_count.return_value = True
        self.mock_sheets.sync_users.return_value = True
        self.mock_sheets.fetch_user_statuses.return_value = {}

        self.daemon = BotDaemon(
            bot_client=self.mock_client,
            prefs_mgr=self.prefs_mgr,
            listing_db=self.listing_db,
            sheets_client=self.mock_sheets,
            webapp_url="https://app.rentsearch.local",
            poll_timeout=1,
        )

    def tearDown(self):
        self.daemon.stop()
        self.listing_db.close()
        shutil.rmtree(self.temp_dir, ignore_errors=True)


class TestUnrecognizedUserAccess(BaseAccessControlTestCase):
    """Test Case 1: Unrecognized User Defaults to 'pending'."""

    def test_unrecognized_user_message_defaults_to_pending_and_sends_waiting_notice(self):
        chat_id = "90001"
        self.assertIsNone(self.listing_db.get_user_status(chat_id))

        update = make_message_update(chat_id, "/start", username="alice")
        self.daemon._handle_update(update)

        # 1. DB user status is 'pending', request count 0
        self.assertEqual(self.listing_db.get_user_status(chat_id), "pending")
        users = self.listing_db.get_all_users()
        user_row = next((u for u in users if u["chat_id"] == chat_id), None)
        self.assertIsNotNone(user_row)
        self.assertEqual(user_row["username"], "alice")
        self.assertEqual(user_row["status"], "pending")
        self.assertEqual(user_row["request_count"], 0)

        # 2. Localized waiting notice sent
        self.mock_client._api_call.assert_called()
        call_args = self.mock_client._api_call.call_args[0]
        self.assertEqual(call_args[0], "sendMessage")
        payload = call_args[1]
        self.assertEqual(payload["chat_id"], chat_id)
        self.assertIn("⏳", payload["text"])
        self.assertIn("подтверждения администратора", payload["text"])

        # 3. Onboarding wizard was NOT started
        prefs = self.prefs_mgr.get_user_preferences(chat_id)
        self.assertIsNone(prefs.onboarding_step)

    def test_unrecognized_user_callback_defaults_to_pending_and_alerts(self):
        chat_id = "90002"
        self.assertIsNone(self.listing_db.get_user_status(chat_id))

        update = make_callback_update(chat_id, "cmd:check_now", query_id="q_unrec")
        self.daemon._handle_update(update)

        self.assertEqual(self.listing_db.get_user_status(chat_id), "pending")
        self.mock_client.answer_callback_query.assert_called_with(
            "q_unrec",
            text="⏳ Аккаунт ожидает подтверждения администратора",
            show_alert=True,
        )

    def test_unrecognized_user_cannot_trigger_scan(self):
        chat_id = "90003"
        update = make_message_update(chat_id, "/check_now")

        with patch("main.run_pipeline") as mock_pipeline:
            self.daemon._handle_update(update)
            mock_pipeline.assert_not_called()

        self.assertEqual(self.listing_db.get_user_status(chat_id), "pending")
        call_args = self.mock_client._api_call.call_args[0]
        self.assertIn("⏳", call_args[1]["text"])


class TestPendingUserAccess(BaseAccessControlTestCase):
    """Test Case 2: 'pending' User Blocked from Functionality."""

    def setUp(self):
        super().setUp()
        self.chat_id = "91001"
        self.listing_db.set_user_status(self.chat_id, "pending")
        self.mock_client._api_call.reset_mock()

    def test_pending_user_blocked_from_check_now_and_search(self):
        update = make_message_update(self.chat_id, "/check_now")

        with patch("main.run_pipeline") as mock_pipeline:
            self.daemon._handle_update(update)
            mock_pipeline.assert_not_called()

        self.assertEqual(self.listing_db.get_user_status(self.chat_id), "pending")
        call_args = self.mock_client._api_call.call_args[0]
        self.assertIn("⏳", call_args[1]["text"])

    def test_pending_user_blocked_from_settings_and_filters(self):
        update = make_message_update(self.chat_id, "/settings")
        self.daemon._handle_update(update)

        call_args = self.mock_client._api_call.call_args[0]
        payload = call_args[1]
        self.assertIn("⏳", payload["text"])
        self.assertNotIn("Текущие настройки поиска", payload["text"])
        self.assertIsNone(payload.get("reply_markup"))

    def test_pending_user_blocked_from_wishlist(self):
        update = make_message_update(self.chat_id, "/wishlist")
        self.daemon._handle_update(update)

        call_args = self.mock_client._api_call.call_args[0]
        payload = call_args[1]
        self.assertIn("⏳", payload["text"])
        self.assertNotIn("❤️", payload["text"])

    def test_pending_user_blocked_from_miniapp_data(self):
        raw_json = json.dumps({"city": "warsaw", "max_price": 4000})
        update = make_message_update(self.chat_id, "", web_app_data=raw_json)
        self.daemon._handle_update(update)

        prefs = self.prefs_mgr.get_user_preferences(self.chat_id)
        self.assertNotEqual(prefs.max_price, 4000.0)
        call_args = self.mock_client._api_call.call_args[0]
        self.assertIn("⏳", call_args[1]["text"])

    def test_pending_user_callback_query_answered_with_alert(self):
        update = make_callback_update(self.chat_id, "cmd:settings", query_id="q_pend")
        self.daemon._handle_update(update)

        self.mock_client.answer_callback_query.assert_called_with(
            "q_pend",
            text="⏳ Аккаунт ожидает подтверждения администратора",
            show_alert=True,
        )


class TestBannedUserAccess(BaseAccessControlTestCase):
    """Test Case 3: 'banned' User Blocked with Denial Message."""

    def setUp(self):
        super().setUp()
        self.chat_id = "92001"
        self.listing_db.set_user_status(self.chat_id, "banned")
        self.mock_client._api_call.reset_mock()

    def test_banned_user_blocked_from_all_commands(self):
        commands = ["/start", "/check_now", "/settings", "/wishlist", "/status", "hello"]

        with patch("main.run_pipeline") as mock_pipeline:
            for cmd in commands:
                self.mock_client._api_call.reset_mock()
                update = make_message_update(self.chat_id, cmd)
                self.daemon._handle_update(update)

                mock_pipeline.assert_not_called()
                self.assertEqual(self.listing_db.get_user_status(self.chat_id), "banned")

                call_args = self.mock_client._api_call.call_args[0]
                payload = call_args[1]
                self.assertIn("⛔", payload["text"])
                self.assertIn("заблокирован", payload["text"])

    def test_banned_user_callback_answered_with_denial_alert(self):
        update = make_callback_update(self.chat_id, "fav:otodom:123", query_id="q_ban")
        self.daemon._handle_update(update)

        self.mock_client.answer_callback_query.assert_called_with(
            "q_ban",
            text="⛔ Доступ запрещён",
            show_alert=True,
        )

    def test_banned_user_webapp_submission_rejected(self):
        raw_json = json.dumps({"city": "venezia"})
        update = make_message_update(self.chat_id, "", web_app_data=raw_json)
        self.daemon._handle_update(update)

        call_args = self.mock_client._api_call.call_args[0]
        payload = call_args[1]
        self.assertIn("⛔", payload["text"])


class TestActiveUserAccess(BaseAccessControlTestCase):
    """Test Case 4: 'active' User Granted Full Functionality & Request Count Incremented."""

    def setUp(self):
        super().setUp()
        self.chat_id = "93001"
        self.listing_db.set_user_status(self.chat_id, "active")
        self.mock_client._api_call.reset_mock()

    def test_active_user_granted_full_access_and_increments_request_count(self):
        # 1. /start
        self.daemon._handle_update(make_message_update(self.chat_id, "/start"))
        call_1 = self.mock_client._api_call.call_args[0][1]
        self.assertIn("Шаг 1 из 4", call_1["text"])

        # 2. /settings
        self.daemon._handle_update(make_message_update(self.chat_id, "/settings"))
        call_2 = self.mock_client._api_call.call_args[0][1]
        self.assertIn("Текущие настройки поиска", call_2["text"])

        # 3. /status
        self.daemon._handle_update(make_message_update(self.chat_id, "/status"))
        call_3 = self.mock_client._api_call.call_args[0][1]
        self.assertIn("Статус работы RentSearch", call_3["text"])

        # Verify request count is 3
        users = self.listing_db.get_all_users()
        user_row = next((u for u in users if u["chat_id"] == self.chat_id), None)
        self.assertIsNotNone(user_row)
        self.assertEqual(user_row["request_count"], 3)

    def test_active_user_executes_callbacks_and_increments_count(self):
        update = make_callback_update(self.chat_id, "onboard:city:warsaw", query_id="q_act")
        self.daemon._handle_update(update)

        prefs = self.prefs_mgr.get_user_preferences(self.chat_id)
        self.assertEqual(prefs.city, "warsaw")

        users = self.listing_db.get_all_users()
        user_row = next((u for u in users if u["chat_id"] == self.chat_id), None)
        self.assertIsNotNone(user_row)
        self.assertEqual(user_row["request_count"], 1)


class TestGoogleSheetsSync(BaseAccessControlTestCase):
    """Test Case 5: Google Sheets Sync Pushes & Pulls Statuses."""

    def test_push_user_registration_to_sheets_client(self):
        chat_id = "94001"
        update = make_message_update(chat_id, "/start", username="bob")

        # Capture background registration push
        with patch.object(self.daemon, "_push_user_registration") as mock_push:
            self.daemon._handle_update(update)
            mock_push.assert_called_once_with(chat_id, "bob", "pending")

    def test_pull_status_update_promotes_pending_to_active(self):
        chat_id = "94002"
        self.listing_db.set_user_status(chat_id, "pending")

        # Pending user blocked from /settings
        self.daemon._handle_update(make_message_update(chat_id, "/settings"))
        self.assertIn("⏳", self.mock_client._api_call.call_args[0][1]["text"])

        # Google Sheets admin promotes user to active
        self.mock_sheets.fetch_user_statuses.return_value = {chat_id: "active"}
        updated = self.daemon.sync_whitelist_from_sheets()

        self.assertEqual(updated, 1)
        self.assertEqual(self.listing_db.get_user_status(chat_id), "active")

        # User notified of activation
        notify_call = self.mock_client._api_call.call_args[0][1]
        self.assertIn("🎉", notify_call["text"])
        self.assertIn("активирован", notify_call["text"])

        # Subsequent /settings request succeeds immediately
        self.mock_client._api_call.reset_mock()
        self.daemon._handle_update(make_message_update(chat_id, "/settings"))
        self.assertIn("Текущие настройки поиска", self.mock_client._api_call.call_args[0][1]["text"])

    def test_pull_status_update_bans_active_user(self):
        chat_id = "94003"
        self.listing_db.set_user_status(chat_id, "active")

        # Admin bans user in Google Sheets
        self.mock_sheets.fetch_user_statuses.return_value = {chat_id: "banned"}
        updated = self.daemon.sync_whitelist_from_sheets()

        self.assertEqual(updated, 1)
        self.assertEqual(self.listing_db.get_user_status(chat_id), "banned")

        # Subsequent check blocked
        self.mock_client._api_call.reset_mock()
        self.daemon._handle_update(make_message_update(chat_id, "/check_now"))
        self.assertIn("⛔", self.mock_client._api_call.call_args[0][1]["text"])

    def test_mock_webhook_server_real_http_roundtrip_users_and_access(self):
        with MockWebhookServer() as server:
            client = SheetsClient(webhook_url=server.url)

            # 1. Register user
            ok = client.register_user("94004", "integration_user", "pending", 0)
            self.assertTrue(ok)
            self.assertEqual(len(server.received_payloads), 1)
            payload = server.received_payloads[0]
            self.assertEqual(payload.get("sheet_tab"), "Users & Access")
            item = payload["items"][0]
            self.assertEqual(item["chat_id"], "94004")
            self.assertEqual(item["status"], "pending")

            # 2. Fetch user statuses via GET
            statuses = client.fetch_user_statuses()
            self.assertIsNotNone(statuses)
            self.assertEqual(statuses.get("94004"), "pending")

            # 3. Simulate admin updating status to active directly in sheet
            server.simulate_admin_set_status("94004", "active", "integration_user")
            updated_statuses = client.fetch_user_statuses()
            self.assertEqual(updated_statuses.get("94004"), "active")

            # 4. Sync remote status to local SQLite DB
            synced_count = client.sync_to_db(self.listing_db)
            self.assertEqual(synced_count, 1)
            self.assertEqual(self.listing_db.get_user_status("94004"), "active")


class TestOfflineAndUnconfiguredWebhook(BaseAccessControlTestCase):
    """Test Case 6: Offline & Unset Google Sheets Webhook Handling."""

    def test_sheets_client_unconfigured_webhook_empty_url(self):
        client = SheetsClient(webhook_url="")
        self.assertFalse(client.is_configured())
        self.assertFalse(client.is_valid_url())

        self.assertIsNone(client.fetch_user_statuses())
        self.assertFalse(client.register_user("123", "test", "pending", 0))
        self.assertFalse(client.update_user_request_count("123", 5))
        self.assertFalse(client.sync_users([{"chat_id": "123", "status": "pending"}]))
        self.assertEqual(client.sync_from_db(self.listing_db), 0)
        self.assertEqual(client.sync_to_db(self.listing_db), 0)

    def test_sheets_client_placeholder_webhook_url(self):
        client = SheetsClient(webhook_url="https://script.google.com/macros/s/YOUR_DEPLOYMENT_ID/exec")
        self.assertFalse(client.is_configured())
        self.assertIsNone(client.fetch_user_statuses())
        self.assertFalse(client.register_user("123", "test", "pending", 0))

    def test_sheets_sync_recovers_from_http_500_server_error(self):
        with MockWebhookServer(error_status=500) as server:
            client = SheetsClient(webhook_url=server.url, max_retries=1, backoff_factor=0.01)
            daemon = BotDaemon(
                bot_client=self.mock_client,
                listing_db=self.listing_db,
                sheets_client=client,
            )

            updated = daemon.sync_whitelist_from_sheets()
            self.assertEqual(updated, 0)

            # Local gatekeeping operations continue without disruption
            self.listing_db.set_user_status("95001", "active")
            daemon._handle_update(make_message_update("95001", "/status"))
            self.assertIn("Статус работы RentSearch", self.mock_client._api_call.call_args[0][1]["text"])


class TestSchedulerProtectionAndBackwardsCompatibility(BaseAccessControlTestCase):
    """Test Case 7: Zero Regressions & Scheduler Protection."""

    def test_scheduler_skips_pending_and_banned_users(self):
        # 1. Active user
        self.listing_db.set_user_status("active_1", "active")
        p_active = self.prefs_mgr.get_user_preferences("active_1")
        p_active.schedule_interval_hours = 1
        p_active.last_scan_at = None
        self.prefs_mgr.save_user_preferences(p_active)

        # 2. Pending user
        self.listing_db.set_user_status("pending_1", "pending")
        p_pending = self.prefs_mgr.get_user_preferences("pending_1")
        p_pending.schedule_interval_hours = 1
        p_pending.last_scan_at = None
        self.prefs_mgr.save_user_preferences(p_pending)

        # 3. Banned user
        self.listing_db.set_user_status("banned_1", "banned")
        p_banned = self.prefs_mgr.get_user_preferences("banned_1")
        p_banned.schedule_interval_hours = 1
        p_banned.last_scan_at = None
        self.prefs_mgr.save_user_preferences(p_banned)

        with patch.object(self.daemon, "handle_check_now") as mock_check:
            self.daemon._run_scheduler_pass()

            mock_check.assert_called_once_with("active_1")
            self.assertEqual(mock_check.call_count, 1)

    def test_daemon_backwards_compatible_with_mock_listing_db(self):
        daemon = BotDaemon(
            bot_client=self.mock_client,
            prefs_mgr=self.prefs_mgr,
            listing_db=MagicMock(),
        )
        # Should not raise exception
        daemon.handle_start("12345")
        daemon.handle_settings("12345")
        daemon.handle_wishlist("12345")

    def test_daemon_backwards_compatible_with_none_listing_db(self):
        daemon = BotDaemon(
            bot_client=self.mock_client,
            prefs_mgr=self.prefs_mgr,
            listing_db=None,
        )
        daemon._handle_update(make_message_update("12345", "/start"))
        self.assertIn("Шаг 1 из 4", self.mock_client._api_call.call_args[0][1]["text"])


if __name__ == "__main__":
    unittest.main()
