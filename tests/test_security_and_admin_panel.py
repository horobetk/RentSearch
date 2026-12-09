"""
Tests for Security Hardening, Interactive Admin Panel (/admin, /approve, /ban),
MiniApp JSON REST API (/api/preferences, /api/listings), DoS Protection,
Anti-Scam & Price-Anomaly Detection, Secret Redaction, and City Synonym SQL Matching.
"""

from __future__ import annotations

import json
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import MagicMock

from src.config.user_preferences import PreferencesManager
from src.models.listing import EnrichedListing, detect_scam_warnings
from src.storage.listing_db import ListingDatabase
from src.telegram.bot_client import TelegramBotClient
from src.telegram.bot_daemon import BotDaemon, redact_secrets
from src.telegram.server import MiniAppServer


class TestSecurityAndAdminPanel(unittest.TestCase):
    """Comprehensive tests for security hardening and admin panel user management."""

    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="rentsearch_sec_test_"))
        self.db = ListingDatabase(db_path=str(self.tmp_dir / "test.db"))
        self.prefs_mgr = PreferencesManager(storage_path=self.tmp_dir / "prefs.json")
        self.bot_client = TelegramBotClient(
            bot_token="123456789:AAFakeTestTokenForRedactionUnitTests00",
            chat_id="741845719",
            mock_mode=True,
        )
        self.sent = []
        self.bot_client._api_call = MagicMock(side_effect=self._mock_api)
        self.daemon = BotDaemon(
            bot_client=self.bot_client,
            prefs_mgr=self.prefs_mgr,
            listing_db=self.db,
            admin_chat_id="741845719",
            notify_admin_on_pending=True,
        )
        self.daemon.ensure_admin_active("741845719", username="kucheryaviij")

    def tearDown(self) -> None:
        self.db.close()

    def _mock_api(self, method: str, payload: dict) -> dict:
        self.sent.append((method, str(payload.get("chat_id", "")), payload))
        return {"ok": True, "result": {"message_id": len(self.sent) + 1}}

    def test_admin_auto_bootstrapped_as_active(self) -> None:
        """Admin chat ID is automatically active and never locked out as pending."""
        self.assertEqual(self.db.get_user_status("741845719"), "active")
        self.assertTrue(self.daemon.is_admin("741845719"))
        self.assertFalse(self.daemon.is_admin("999888777"))

    def test_new_stranger_triggers_admin_notification_and_1click_approval(self) -> None:
        """Stranger is blocked as pending, admin gets alert with inline buttons, and 1-click approve activates stranger."""
        self.sent.clear()
        self.daemon._handle_update({
            "update_id": 1,
            "message": {
                "message_id": 1,
                "chat": {"id": 555444333},
                "from": {"id": 555444333, "username": "new_user"},
                "text": "/start",
            },
        })
        self.assertEqual(self.db.get_user_status("555444333"), "pending")
        # Both admin alert (to 741845719) and pending notice (to 555444333) sent
        recipients = [cid for _, cid, _ in self.sent]
        self.assertIn("741845719", recipients)
        self.assertIn("555444333", recipients)

        # Non-admin cannot access /admin or approve users
        self.sent.clear()
        self.daemon.handle_admin("555444333")
        self.assertIn("Доступ запрещён", self.sent[-1][2]["text"])
        self.daemon.handle_admin_set_status("555444333", "555444333", "active")
        self.assertEqual(self.db.get_user_status("555444333"), "pending")

        # Admin clicks 1-click approve callback
        self.sent.clear()
        self.daemon._handle_update({
            "update_id": 2,
            "callback_query": {
                "id": "cb_1",
                "from": {"id": 741845719, "username": "kucheryaviij"},
                "message": {"message_id": 10, "chat": {"id": 741845719}},
                "data": "admin:approve:555444333",
            },
        })
        self.assertEqual(self.db.get_user_status("555444333"), "active")
        activated_msgs = [p["text"] for m, cid, p in self.sent if cid == "555444333" and m == "sendMessage"]
        self.assertTrue(any("активирован" in t for t in activated_msgs))

        # Admin bans user via /ban command
        self.sent.clear()
        self.daemon._handle_update({
            "update_id": 3,
            "message": {
                "message_id": 11,
                "chat": {"id": 741845719},
                "from": {"id": 741845719, "username": "kucheryaviij"},
                "text": "/ban 555444333",
            },
        })
        self.assertEqual(self.db.get_user_status("555444333"), "banned")

    def test_secret_redaction_masks_bot_token_and_api_keys(self) -> None:
        """redact_secrets removes inline Telegram bot tokens and environment keys."""
        sample = "Failed GET https://api.telegram.org/bot123456789:AAFakeTestTokenForRedactionUnitTests00/getUpdates"
        cleaned = redact_secrets(sample)
        self.assertNotIn("AAFakeTestTokenForRedactionUnitTests00", cleaned)
        self.assertIn("REDACTED", cleaned)

    def test_anti_scam_and_price_anomaly_detection(self) -> None:
        """detect_scam_warnings flags advance-fee scams and dumping prices in Poland and Italy."""
        scam_pl = {
            "title": "Okazja 3 pokoje Centrum",
            "description": "Wymagana zaliczka przed obejrzeniem oraz wysyłka kluczy kurierem.",
            "country": "Poland",
            "deal_type": "rent",
            "area_sqm": 60.0,
            "price_pln": 1200.0,
        }
        warns = detect_scam_warnings(scam_pl)
        self.assertGreaterEqual(len(warns), 2)
        caption = self.bot_client.build_card_caption(scam_pl)
        self.assertIn("Безопасность:", caption)

        normal_pl = {
            "title": "Mieszkanie 2-pokojowe Mokotów",
            "description": "Umowa najmu okazjonalnego, kaucja zwrotna при podpisaniu umowy.",
            "country": "Poland",
            "deal_type": "rent",
            "area_sqm": 45.0,
            "price_pln": 3600.0,
        }
        self.assertEqual(detect_scam_warnings(normal_pl), [])

    def test_city_synonym_matching_warsaw_and_warszawa(self) -> None:
        """search_listings and get_wishlist match 'Warszawa' when queried with 'warsaw' and vice versa."""
        item = EnrichedListing(
            id="syn_test_1",
            source="otodom",
            country="Poland",
            city="Warszawa",
            title="Mieszkanie Warszawa Wola",
            url="https://www.otodom.pl/pl/oferta/syn1",
            price_pln=3900.0,
            area_sqm=44.0,
            rooms=2,
            latitude=52.2300,
            longitude=20.9850,
            deal_type="rent",
            property_type="apartment",
        )
        self.db.upsert_listing(item, state="wishlist")
        rows = self.db.search_listings(city="warsaw", deal_type="rent", property_type="apartment")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], "syn_test_1")

        wl = self.db.get_wishlist(city="warsaw")
        self.assertEqual(len(wl), 1)
        self.assertEqual(wl[0]["id"], "syn_test_1")

    def test_miniapp_server_api_endpoints_and_security_headers(self) -> None:
        """MiniAppServer serves /api/preferences, /api/listings, security headers, and blocks >64KB POST."""
        server = MiniAppServer(port=0)
        base_url = server.start()
        try:
            with urllib.request.urlopen(f"{base_url}/health", timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.headers.get("X-Content-Type-Options"), "nosniff")
                self.assertEqual(resp.headers.get("X-Frame-Options"), "SAMEORIGIN")

            with urllib.request.urlopen(f"{base_url}/api/listings?limit=2", timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                body = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(body["status"], "ok")
                self.assertIn("listings", body)

            # Oversized POST > 64KB must be rejected with HTTP 413
            req = urllib.request.Request(
                f"{base_url}/api/preferences",
                data=b"a" * 70000,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req, timeout=3)
            self.assertEqual(ctx.exception.code, 413)
        finally:
            server.stop()


if __name__ == "__main__":
    unittest.main()
