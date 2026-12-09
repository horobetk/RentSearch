"""
Automated verification suite for Variant 2 Hybrid Architecture & Telegram Serverless migration:
- MiniAppServer REST endpoints (/api/wishlist, /api/decisions, /api/admin/users, /api/admin/status)
- TelegramBotClient.set_chat_menu_button()
- main.py --set-menu-button and push_listings_to_tgcloud()
- Static validation of tgcloud.jsonc, workflows, MiniApp 2.0 (app.html + api-bridge.js), and GAS code.gs
"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import MagicMock, patch

from main import parse_args, push_listings_to_tgcloud
from src.models.listing import EnrichedListing
from src.storage.listing_db import ListingDatabase
from src.telegram.bot_client import TelegramBotClient
from src.telegram.server import MiniAppServer

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class TestHybridBridgeAndServerless(unittest.TestCase):
    """Tests for Variant 2 hybrid bridge endpoints, Menu Button, workflows, and GAS webhook."""

    def test_miniapp_server_serves_app_html_and_api_bridge(self) -> None:
        server = MiniAppServer(port=0)
        base_url = server.start()
        try:
            with urllib.request.urlopen(f"{base_url}/app.html", timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                body = resp.read().decode("utf-8")
                self.assertIn("RentSearch", body)
                self.assertIn("api-bridge.js", body)
                self.assertIn("L.polygon", body)

            with urllib.request.urlopen(f"{base_url}/api-bridge.js", timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                js = resp.read().decode("utf-8")
                self.assertIn("Telegram.WebApp", js)
                self.assertIn("Serverless", js)
        finally:
            server.stop()

    def test_miniapp_server_decisions_wishlist_and_admin_endpoints(self) -> None:
        tmp_dir = Path(tempfile.mkdtemp(prefix="rentsearch_hybrid_"))
        db_file = tmp_dir / "hybrid.db"
        db = ListingDatabase(db_path=str(db_file))
        db.register_user("741845719", username="kucheryaviij")
        db.set_user_status("741845719", "active")
        db.register_user("999000111", username="guest_user")
        db.upsert_listing(
            EnrichedListing(
                id="hybrid_01",
                source="otodom",
                country="Poland",
                city="Warszawa",
                title="Test Hybrid Flat",
                url="https://www.otodom.pl/pl/oferta/hybrid1",
                price_pln=3900.0,
                area_sqm=45.0,
                rooms=2,
                latitude=52.23,
                longitude=21.01,
            ),
            state="new",
        )
        db.close()

        with patch.dict(os.environ, {"RENTSEARCH_DB_PATH": str(db_file), "TELEGRAM_CHAT_ID": "741845719"}):
            server = MiniAppServer(port=0)
            base_url = server.start()
            try:
                # 1. Save decision wishlist
                req_dec = urllib.request.Request(
                    f"{base_url}/api/decisions",
                    data=json.dumps({"chat_id": "741845719", "listing_id": "otodom:hybrid_01", "state": "wishlist"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req_dec, timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertTrue(json.loads(resp.read().decode("utf-8"))["updated"])

                # 2. Fetch wishlist
                with urllib.request.urlopen(f"{base_url}/api/wishlist?chat_id=741845719", timeout=3) as resp:
                    wl = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(wl["count"], 1)
                    self.assertEqual(wl["listings"][0]["id"], "hybrid_01")

                # 3. Non-admin forbidden from /api/admin/users
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(f"{base_url}/api/admin/users?chat_id=999000111", timeout=3)
                self.assertEqual(ctx.exception.code, 403)

                # 4. Admin lists users & approves guest_user
                with urllib.request.urlopen(f"{base_url}/api/admin/users?chat_id=741845719", timeout=3) as resp:
                    users_res = json.loads(resp.read().decode("utf-8"))
                    self.assertGreaterEqual(users_res["count"], 2)

                req_status = urllib.request.Request(
                    f"{base_url}/api/admin/status",
                    data=json.dumps({"admin_chat_id": "741845719", "target_chat_id": "999000111", "status": "active"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req_status, timeout=3) as resp:
                    st_res = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(st_res["new_status"], "active")
            finally:
                server.stop()

    def test_set_chat_menu_button_and_cli_arg(self) -> None:
        args = parse_args(["--set-menu-button", "--webapp-url", "https://example.github.io/RentSearch"])
        self.assertTrue(args.set_menu_button)

        client = TelegramBotClient(bot_token="123456789:TEST", chat_id="741845719", mock_mode=True)
        client._api_call = MagicMock(return_value={"ok": True, "result": True})

        bad_res = client.set_chat_menu_button("http://127.0.0.1:8080")
        self.assertFalse(bad_res["ok"])

        ok_res = client.set_chat_menu_button("https://user.github.io/RentSearch/")
        self.assertTrue(ok_res["ok"])
        client._api_call.assert_called_once()
        payload = client._api_call.call_args[0][1]
        self.assertEqual(payload["menu_button"]["type"], "web_app")
        self.assertEqual(payload["menu_button"]["web_app"]["url"], "https://user.github.io/RentSearch/app.html")

        client._api_call.reset_mock()
        q_url = "https://user.github.io/RentSearch/app.html?api=https://script.google.com/macros/s/abc/exec"
        self.assertTrue(client.set_chat_menu_button(q_url)["ok"])
        self.assertEqual(client._api_call.call_args[0][1]["menu_button"]["web_app"]["url"], q_url)

    def test_push_listings_to_tgcloud_hook(self) -> None:
        listing = EnrichedListing(
            id="tg_push_1",
            source="otodom",
            country="Poland",
            city="Warszawa",
            title="Test Push",
            url="https://otodom.pl/1",
            price_pln=3500.0,
            area_sqm=40.0,
            rooms=2,
            latitude=52.23,
            longitude=21.01,
        )
        skipped = push_listings_to_tgcloud([listing], ingest_url="")
        self.assertEqual(skipped["status"], "skipped")

        mock_resp = MagicMock(ok=True, status_code=200)
        mock_resp.json.return_value = {"status": "ok", "upserted": 1}
        with patch("requests.post", return_value=mock_resp) as mock_post:
            res = push_listings_to_tgcloud(
                [listing],
                ingest_url="https://app123.tgcloud.ai/api/ingestListings",
                ingest_secret="sec123",
            )
            self.assertEqual(res["status"], "ok")
            self.assertEqual(res["upserted"], 1)
            mock_post.assert_called_once()

    def test_static_config_gas_webhook_and_workflows_exist(self) -> None:
        gas = (PROJECT_ROOT / "google_apps_script" / "code.gs").read_text(encoding="utf-8")
        self.assertIn('HtmlService.createHtmlOutput("OK")', gas)
        self.assertIn("handleTelegramWebhookUpdate", gas)
        self.assertIn("setTelegramWebhook", gas)
        self.assertIn("setTelegramMenuButton", gas)
        self.assertIn("getListingsResponse", gas)

        tgcloud_json = (PROJECT_ROOT / "tgcloud.jsonc").read_text(encoding="utf-8")
        self.assertIn("src/telegram/webapp", tgcloud_json)
        self.assertIn("syncSheets", tgcloud_json)

        sched_wf = (PROJECT_ROOT / ".github" / "workflows" / "scheduled-scan.yml").read_text(encoding="utf-8")
        self.assertIn("cron:", sched_wf)
        self.assertIn("main.py --live", sched_wf)

        tg_wf = (PROJECT_ROOT / ".github" / "workflows" / "deploy-tgcloud.yml").read_text(encoding="utf-8")
        self.assertIn("npx --yes tgcloud push", tg_wf)

    def test_cloud_ux_fixes_bridge_gas_and_app_html(self) -> None:
        bridge = (PROJECT_ROOT / "src" / "telegram" / "webapp" / "api-bridge.js").read_text(encoding="utf-8")
        # Cloud action/chat_id/initData must win over payload fields (e.g. action: "save_settings")
        idx_assign = bridge.index("const bodyPayload = Object.assign(")
        snippet = bridge[idx_assign:idx_assign + 180]
        self.assertGreater(snippet.index("{ action, chat_id: user.chat_id"), snippet.index("paramsOrBody || {}"))

        gas = (PROJECT_ROOT / "google_apps_script" / "code.gs").read_text(encoding="utf-8")
        self.assertIn('action === "save_settings"', gas)
        self.assertIn("handleCleanupSampleRows", gas)
        self.assertIn("st === \"wishlist\"", gas)
        self.assertIn("stress_|sample_|demo_", gas)

        app_html = (PROJECT_ROOT / "src" / "telegram" / "webapp" / "app.html").read_text(encoding="utf-8")
        self.assertNotIn("demo_1", app_html)
        self.assertNotIn("move-in-date", app_html)
        self.assertIn('id="feed-empty-state"', app_html)
        self.assertIn('id="saved-filters-list"', app_html)
        self.assertIn('id="wishlist-detail-modal"', app_html)
        self.assertIn("buildOutreachData", app_html)

    def test_repairs_legacy_old_coords_fk_references_on_init(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "legacy_fk.db"
            # Bootstrap a clean DB, then simulate the broken _listings_old_coords FK state
            db = ListingDatabase(str(db_path))
            try:
                listing = EnrichedListing(
                    id="fk_test_1",
                    source="olx",
                    country="Poland",
                    city="Warszawa",
                    title="FK Repair Test Flat",
                    url="https://example.com/fk_test_1",
                    price_pln=3200.0,
                    area_sqm=40.0,
                    rooms=2,
                    latitude=52.2297,
                    longitude=21.0122,
                )
                db.upsert_listing(listing)
            finally:
                db.close()

            conn = sqlite3.connect(str(db_path))
            conn.executescript(
                """
                PRAGMA foreign_keys=OFF;
                DROP TABLE IF EXISTS user_decisions;
                CREATE TABLE user_decisions (
                    chat_id TEXT NOT NULL,
                    composite_id TEXT NOT NULL,
                    state TEXT NOT NULL CHECK(state IN ('new', 'wishlist', 'archived')),
                    updated_at TEXT NOT NULL,
                    notes TEXT,
                    PRIMARY KEY (chat_id, composite_id),
                    FOREIGN KEY (composite_id) REFERENCES "_listings_old_coords"(composite_id) ON DELETE CASCADE
                );
                DROP TABLE IF EXISTS price_history;
                CREATE TABLE price_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    composite_id TEXT NOT NULL,
                    price REAL NOT NULL,
                    currency TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    FOREIGN KEY (composite_id) REFERENCES "_listings_old_coords"(composite_id) ON DELETE CASCADE
                );
                PRAGMA foreign_keys=ON;
                """
            )
            conn.close()

            repaired_db = ListingDatabase(str(db_path))
            try:
                ok = repaired_db.set_decision("olx:fk_test_1", "741845719", "wishlist", notes="ok")
                self.assertTrue(ok)
                wishlist = repaired_db.get_wishlist(chat_id="741845719")
                self.assertEqual(len(wishlist), 1)
                self.assertEqual(wishlist[0]["composite_id"], "olx:fk_test_1")

                schema_sql = "\n".join(
                    r[0]
                    for r in repaired_db._conn.execute(
                        "SELECT sql FROM sqlite_master WHERE name IN ('user_decisions', 'price_history')"
                    ).fetchall()
                )
                self.assertNotIn("_listings_old_coords", schema_sql)
            finally:
                repaired_db.close()


if __name__ == "__main__":
    unittest.main()
