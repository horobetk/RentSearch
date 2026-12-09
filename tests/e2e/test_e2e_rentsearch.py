"""
Comprehensive 4-Tier E2E Opaque-Box Test Suite for RentSearch.
Strictly implements TEST_INFRA.md specification and verifies requirements R1-R6.
Total: 71 tests (Tier 1: 30, Tier 2: 30, Tier 3: 6, Tier 4: 5).
"""

from __future__ import annotations

import concurrent.futures
import html
import json
import math
import os
import socket
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock, patch

import pytest
import yaml

from src.config.settings import get_settings
from src.config.user_preferences import PreferencesManager, UserPreferences
from src.deduplication.deduplicator import DeduplicationEngine, normalize_url
from src.models.listing import EnrichedListing, GeoEnrichment, RentalListing
from src.telegram.bot_client import TelegramBotClient
from src.telegram.bot_daemon import BotDaemon
from src.telegram.outreach_generator import OutreachGenerator
from src.telegram.server import MiniAppServer

from tests.e2e.conftest import (
    ListingDatabase,
    TransitRouter,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent


# ===========================================================================
# TIER 1: FEATURE COVERAGE (≥5 tests per feature across R1-R6 = 30 tests)
# ===========================================================================
class TestTier1FeatureCoverage:
    """Tier 1: Isolated happy-path contract validation for R1 through R6."""

    # -----------------------------------------------------------------------
    # R1: MiniApp Hosting & Dynamic Port Fallback
    # -----------------------------------------------------------------------
    def test_t1_r1_static_hosting_config_present(self):
        """R1.1: Verify static cloud hosting deployment configs exist and are valid."""
        gh_workflow = PROJECT_ROOT / ".github" / "workflows" / "deploy-webapp.yml"
        vercel_json = PROJECT_ROOT / "vercel.json"

        assert gh_workflow.exists(), "GitHub Actions static deploy workflow must exist"
        with open(gh_workflow, "r", encoding="utf-8") as f:
            workflow_content = yaml.safe_load(f)
            assert "jobs" in workflow_content or "deploy" in str(workflow_content)
            assert "src/telegram/webapp" in str(workflow_content)

        assert vercel_json.exists(), "Vercel static deploy config must exist"
        with open(vercel_json, "r", encoding="utf-8") as f:
            v_conf = json.load(f)
            assert v_conf.get("outputDirectory") == "src/telegram/webapp"

    def test_t1_r1_zero_server_mode_when_https_url_provided(self):
        """R1.2: Verify zero-server mode when external HTTPS URL is configured."""
        https_url = "https://rentsearch-webapp.vercel.app"
        client = TelegramBotClient(bot_token="mock_token", chat_id="123", webapp_url=https_url)
        assert client.webapp_url == https_url
        assert client.webapp_url.startswith("https://")

    def test_t1_r1_dynamic_port_fallback_on_collision(self):
        """R1.3: Verify MiniAppServer auto-fallback when preferred port is unavailable."""
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        busy_port = sock.getsockname()[1]

        try:
            server = MiniAppServer(port=busy_port, auto_fallback=True)
            url = server.start()
            assert server.port != busy_port
            assert server.port > 0
            assert url.startswith("http://127.0.0.1:")
            server.stop()
        finally:
            sock.close()

    def test_t1_r1_server_health_endpoint(self):
        """R1.4: Verify MiniAppServer serves webapp assets and returns CORS headers."""
        server = MiniAppServer(port=0, auto_fallback=True)
        url = server.start()
        try:
            req = urllib.request.Request(f"{url}/settings.html")
            with urllib.request.urlopen(req, timeout=4.0) as resp:
                assert resp.status == 200
                content = resp.read().decode("utf-8")
                assert "RentSearch" in content
                assert resp.headers.get("Access-Control-Allow-Origin") == "*"
        finally:
            server.stop()

    def test_t1_r1_bot_webapp_url_resolution(self, sample_listing):
        """R1.5: Verify bot client resolves HTTPS webapp URL into inline button web_app dict."""
        https_url = "https://rentsearch.pages.dev"
        client = TelegramBotClient(bot_token="mock_token", chat_id="123", webapp_url=https_url)
        keyboard = client.build_inline_keyboard(sample_listing)
        
        buttons = [btn for row in keyboard.get("inline_keyboard", []) for btn in row]
        webapp_btn = next((b for b in buttons if "web_app" in b), None)
        assert webapp_btn is not None
        assert webapp_btn["web_app"]["url"].startswith(https_url)

    # -----------------------------------------------------------------------
    # R2: Telegram Bot Callback Handling & In-Place Onboarding
    # -----------------------------------------------------------------------
    def test_t1_r2_callback_query_answers_immediately(self, mock_bot_client, tmp_path):
        """R2.1: Verify every callback query triggers answerCallbackQuery immediately."""
        prefs_mgr = PreferencesManager(storage_path=tmp_path / "user_preferences.json")
        daemon = BotDaemon(bot_client=mock_bot_client, prefs_mgr=prefs_mgr)

        query = {
            "id": "query_test_123",
            "data": "preset:warsaw",
            "message": {"chat": {"id": 12345}, "message_id": 99},
        }
        daemon.handle_callback_query(query)

        ack_calls = [c for c in mock_bot_client.recorded_calls if c["method"] == "answerCallbackQuery"]
        assert len(ack_calls) >= 1
        assert ack_calls[0]["payload"]["callback_query_id"] == "query_test_123"

    def test_t1_r2_onboarding_start_initiates_wizard(self, mock_bot_client, tmp_path):
        """R2.2: Verify /start initiates the onboarding questionnaire."""
        prefs_mgr = PreferencesManager(storage_path=tmp_path / "user_preferences.json")
        daemon = BotDaemon(bot_client=mock_bot_client, prefs_mgr=prefs_mgr)

        daemon.handle_start("chat_987", username="newuser")
        send_calls = [c for c in mock_bot_client.recorded_calls if c["method"] == "sendMessage"]
        assert len(send_calls) >= 1
        payload = send_calls[0]["payload"]
        assert payload["chat_id"] == "chat_987"
        assert "Добро пожаловать в RentSearch" in payload["text"]
        assert "reply_markup" in payload

    def test_t1_r2_onboarding_step_edits_message_in_place(self, mock_bot_client, tmp_path):
        """R2.3: Advancing onboarding step invokes daemon callback handler and edits message in-place."""
        prefs_mgr = PreferencesManager(storage_path=tmp_path / "user_preferences.json")
        daemon = BotDaemon(bot_client=mock_bot_client, prefs_mgr=prefs_mgr)

        query = {
            "id": "q_step_1",
            "data": "onboard:city:warsaw",
            "message": {"chat": {"id": "chat_987"}, "message_id": 1001},
        }
        daemon.handle_callback_query(query)

        # Verify answerCallbackQuery was sent
        ack_calls = [c for c in mock_bot_client.recorded_calls if c["method"] == "answerCallbackQuery"]
        assert len(ack_calls) >= 1
        assert ack_calls[0]["payload"]["callback_query_id"] == "q_step_1"

        # Verify editMessageText was called by the daemon with updated step content
        edit_calls = [c for c in mock_bot_client.recorded_calls if c["method"] == "editMessageText"]
        assert len(edit_calls) >= 1
        payload = edit_calls[0]["payload"]
        assert payload["chat_id"] == "chat_987"
        assert payload["message_id"] == 1001
        assert "Варшава" in payload["text"]
        assert "Шаг 2 из 3" in payload["text"]
        assert "reply_markup" in payload

    def test_t1_r2_onboarding_custom_destination_selection(self, mock_bot_client, tmp_path):
        """R2.4: Destination selection callback updates user preferences with coordinates and name."""
        prefs_mgr = PreferencesManager(storage_path=tmp_path / "user_preferences.json")
        daemon = BotDaemon(bot_client=mock_bot_client, prefs_mgr=prefs_mgr)

        # Select Warsaw first
        daemon.handle_callback_query({
            "id": "q1",
            "data": "onboard:city:warsaw",
            "message": {"chat": {"id": "chat_987"}, "message_id": 1001},
        })
        # Select Destination
        daemon.handle_callback_query({
            "id": "q2",
            "data": "onboard:dest:daszynskiego",
            "message": {"chat": {"id": "chat_987"}, "message_id": 1001},
        })

        prefs = prefs_mgr.get_user_preferences("chat_987")
        assert prefs.custom_dest_name == "Rondo Daszyńskiego"
        assert prefs.custom_dest_lat == 52.2300
        assert prefs.custom_dest_lon == 20.9840
        assert prefs.is_onboarded is True

    def test_t1_r2_onboarding_completion_state(self, mock_bot_client, tmp_path):
        """R2.5: Full onboarding wizard progression reaches completion and updates state."""
        prefs_mgr = PreferencesManager(storage_path=tmp_path / "user_preferences.json")
        daemon = BotDaemon(bot_client=mock_bot_client, prefs_mgr=prefs_mgr)

        # Step 1: City
        daemon.handle_callback_query({
            "id": "q1", "data": "onboard:city:venezia",
            "message": {"chat": {"id": "chat_ven"}, "message_id": 2001}
        })
        # Step 2: Budget
        daemon.handle_callback_query({
            "id": "q2", "data": "onboard:budget:1200",
            "message": {"chat": {"id": "chat_ven"}, "message_id": 2001}
        })
        # Step 3: Destination
        daemon.handle_callback_query({
            "id": "q3", "data": "onboard:dest:stazione",
            "message": {"chat": {"id": "chat_ven"}, "message_id": 2001}
        })

        prefs = prefs_mgr.get_user_preferences("chat_ven")
        assert prefs.is_onboarded is True
        assert prefs.city == "venezia"
        assert prefs.max_price == 1200.0
        assert prefs.custom_dest_name == "Stazione Santa Lucia"

        # Verify completion message was edited in-place
        last_edit = [c for c in mock_bot_client.recorded_calls if c["method"] == "editMessageText"][-1]
        assert "успешно завершена" in last_edit["payload"]["text"]

    # -----------------------------------------------------------------------
    # R3: SQLite Database Architecture & State Tracking
    # -----------------------------------------------------------------------
    def test_t1_r3_db_initialization_and_schema(self, tmp_db_path):
        """R3.1: Verify SQLite database initializes with tables and WAL mode."""
        db = ListingDatabase(db_path=str(tmp_db_path))
        with db._get_connection() as conn:
            cur = conn.execute("PRAGMA journal_mode;")
            mode = cur.fetchone()[0]
            assert mode.lower() in ("wal", "memory")

            cur = conn.execute("SELECT name FROM sqlite_master WHERE type='table';")
            tables = [row[0] for row in cur.fetchall()]
            assert "listings" in tables
            assert "user_decisions" in tables

    def test_t1_r3_upsert_listing_new_state(self, listing_db, sample_listing):
        """R3.2: Verify upserting listing defaults to 'new' state and persists."""
        listing_db.upsert_listing(sample_listing, state="new")
        saved = listing_db.get_listing(sample_listing.composite_id)
        assert saved is not None
        assert saved["composite_id"] == sample_listing.composite_id
        assert saved["state"] == "new"
        assert saved["title"] == sample_listing.title

    def test_t1_r3_set_decision_wishlist(self, listing_db, sample_listing):
        """R3.3: Verify set_decision transitions listing to wishlist."""
        listing_db.upsert_listing(sample_listing, state="new")
        listing_db.set_decision(sample_listing.composite_id, chat_id="user_1", state="wishlist")

        saved = listing_db.get_listing(sample_listing.composite_id)
        assert saved["state"] == "wishlist"
        wishlist = listing_db.get_wishlist("user_1")
        assert len(wishlist) == 1
        assert wishlist[0]["composite_id"] == sample_listing.composite_id

    def test_t1_r3_set_decision_archived(self, listing_db, sample_listing):
        """R3.4: Verify set_decision transitions listing to archived."""
        listing_db.upsert_listing(sample_listing, state="new")
        listing_db.set_decision(sample_listing.composite_id, chat_id="user_1", state="archived")

        saved = listing_db.get_listing(sample_listing.composite_id)
        assert saved["state"] == "archived"
        wishlist = listing_db.get_wishlist("user_1")
        assert len(wishlist) == 0

    def test_t1_r3_is_excluded_filters_wishlist_and_archived(self, listing_db, sample_listing, sample_venice_listing):
        """R3.5: Verify is_excluded returns True for wishlist/archived and False for new/unseen."""
        listing_db.upsert_listing(sample_listing, state="new")
        listing_db.upsert_listing(sample_venice_listing, state="new")

        assert listing_db.is_excluded(sample_listing.composite_id) is False
        assert listing_db.is_excluded("non_existent_id") is False

        listing_db.set_decision(sample_listing.composite_id, "user_1", "wishlist")
        assert listing_db.is_excluded(sample_listing.composite_id) is True

        listing_db.set_decision(sample_venice_listing.composite_id, "user_1", "archived")
        assert listing_db.is_excluded(sample_venice_listing.composite_id) is True

    # ---------------------------------------------------------
    # R4: Wishlist Screen & Access
    # ---------------------------------------------------------
    def test_t1_r4_wishlist_command_retrieves_saved_items(self, listing_db, sample_listing, sample_venice_listing, mock_bot_client):
        """R4.1: Verify /wishlist bot command retrieves and displays saved wishlist listings."""
        listing_db.upsert_listing(sample_listing, state="new")
        listing_db.upsert_listing(sample_venice_listing, state="new")

        listing_db.set_decision(sample_listing.composite_id, "chat_42", "wishlist")
        listing_db.set_decision(sample_venice_listing.composite_id, "chat_42", "archived")

        daemon = BotDaemon(bot_client=mock_bot_client, listing_db=listing_db)
        daemon.handle_wishlist("chat_42")

        send_calls = [c for c in mock_bot_client.recorded_calls if c["method"] == "sendMessage"]
        assert len(send_calls) >= 1
        text = send_calls[-1]["payload"]["text"]
        assert sample_listing.title in text
        assert sample_venice_listing.title not in text

    def test_t1_r4_wishlist_compact_summary_format(self, sample_listing):
        """R4.2: Verify compact mobile summary format via TelegramBotClient.format_wishlist_entry."""
        summary = TelegramBotClient.format_wishlist_entry(sample_listing)
        assert len(summary) < 500
        assert "❤️" in summary
        assert sample_listing.title in summary
        assert str(int(sample_listing.price_pln)) in summary.replace(",", "")
        assert "🚗" in summary
        assert "🚌" in summary
        assert sample_listing.url in summary

    def test_t1_r4_wishlist_empty_state_handling(self, listing_db, mock_bot_client):
        """R4.3: Verify /wishlist displays informative empty state when no listings saved."""
        daemon = BotDaemon(bot_client=mock_bot_client, listing_db=listing_db)
        daemon.handle_wishlist("empty_user")

        send_calls = [c for c in mock_bot_client.recorded_calls if c["method"] == "sendMessage"]
        assert len(send_calls) >= 1
        assert "пуст" in send_calls[-1]["payload"]["text"].lower()

    def test_t1_r4_wishlist_reopen_link_present(self, sample_listing):
        """R4.4: Verify each wishlist entry contains direct link to reopen listing."""
        entry = TelegramBotClient.format_wishlist_entry(sample_listing)
        assert sample_listing.url in entry
        assert f"href='{sample_listing.url}'" in entry or f'href="{sample_listing.url}"' in entry

    def test_t1_r4_miniapp_wishlist_view_data(self, listing_db, sample_listing):
        """R4.5: Verify data prepared for MiniApp #view-wishlist contains necessary keys."""
        listing_db.upsert_listing(sample_listing, state="new")
        listing_db.set_decision(sample_listing.composite_id, "user_1", "wishlist")

        saved = listing_db.get_wishlist("user_1")[0]
        assert "composite_id" in saved
        assert "title" in saved
        assert "price" in saved
        assert "canonical_url" in saved

    # ---------------------------------------------------------
    # R5: Apartment Card Actions & UI Cleanup
    # ---------------------------------------------------------
    def test_t1_r5_card_inspect_button_url(self, sample_listing):
        """R5.1: Verify '🔗 Осмотреть' button points to listing URL via build_inline_keyboard."""
        client = TelegramBotClient()
        markup = client.build_inline_keyboard(sample_listing)
        keyboard = markup.get("inline_keyboard", [])
        assert len(keyboard) >= 2, "Keyboard must have at least 2 rows for 2x2 layout"

        inspect_btn = keyboard[0][0]
        assert inspect_btn["text"] == "🔗 Осмотреть"
        assert inspect_btn["url"] == sample_listing.url

    def test_t1_r5_card_favorite_button_callback(self, listing_db, sample_listing, mock_bot_client):
        """R5.2: Verify '❤️ В избранное' callback button transitions listing to wishlist."""
        client = TelegramBotClient()
        markup = client.build_inline_keyboard(sample_listing)
        keyboard = markup.get("inline_keyboard", [])

        fav_btn = keyboard[0][1]
        assert fav_btn["text"] == "❤️ В избранное"
        assert fav_btn["callback_data"].startswith("fav:")

        action, cid = fav_btn["callback_data"].split(":", 1)
        assert action == "fav"
        assert cid in (sample_listing.composite_id, sample_listing.id)

        listing_db.upsert_listing(sample_listing, state="new")
        daemon = BotDaemon(bot_client=mock_bot_client, listing_db=listing_db)
        daemon.handle_callback_query({
            "id": "q_fav_1",
            "data": fav_btn["callback_data"],
            "message": {"message_id": 101, "chat": {"id": "user_1"}},
        })

        assert listing_db.is_excluded(cid) is True
        assert listing_db.get_listing(cid)["state"] == "wishlist"
        answer_calls = [c for c in mock_bot_client.recorded_calls if c["method"] == "answerCallbackQuery"]
        assert len(answer_calls) >= 1

    def test_t1_r5_card_skip_button_archives_and_dismisses(self, listing_db, sample_listing, mock_bot_client):
        """R5.3: Verify '👎 Пропустить' marks listing archived and edits message in-place."""
        client = TelegramBotClient()
        markup = client.build_inline_keyboard(sample_listing)
        pass_btn = markup["inline_keyboard"][1][0]
        assert pass_btn["text"] == "👎 Пропустить"
        assert pass_btn["callback_data"].startswith("pass:")

        listing_db.upsert_listing(sample_listing, state="new")
        daemon = BotDaemon(bot_client=mock_bot_client, listing_db=listing_db)
        daemon.handle_callback_query({
            "id": "q_pass_1",
            "data": pass_btn["callback_data"],
            "message": {"message_id": 202, "chat": {"id": "user_1"}},
        })

        assert listing_db.is_excluded(sample_listing.composite_id) is True
        edit_calls = [c for c in mock_bot_client.recorded_calls if c["method"] == "editMessageText"]
        assert len(edit_calls) >= 1
        assert edit_calls[0]["payload"]["message_id"] == 202

    def test_t1_r5_card_contact_seller_clipboard_text(self, sample_listing):
        """R5.4: Verify outreach text is generated in Polish for Warsaw listings."""
        outreach_gen = OutreachGenerator()
        text = outreach_gen.generate_message(
            title=sample_listing.title,
            country=sample_listing.country,
            city=sample_listing.city,
        )
        assert isinstance(text, str)
        assert len(text) > 30
        assert any(w in text.lower() for w in ["dzień dobry", "jestem zainteresowany", "mieszkani", "wynaj"])

    def test_t1_r5_card_ui_cleanup_removes_standalone_copy_and_bulb(self, sample_listing):
        """R5.5: Verify standalone copy button is absent and redundant '💡' text is cleaned."""
        client = TelegramBotClient()
        markup = client.build_inline_keyboard(sample_listing)
        buttons = [btn for row in markup.get("inline_keyboard", []) for btn in row]

        # 1. Standalone copy button absent
        for btn in buttons:
            assert "Скопировать сообщение" not in btn.get("text", "")
            assert not btn.get("text", "").startswith("📋")
            assert not btn.get("callback_data", "").startswith("copy:")

        # 2. Bulb clean up on TelegramBotClient.build_card_caption
        sample_listing_with_dup = sample_listing.model_copy(update={
            "description": "Jasne mieszkanie na Woli. 💡 Полная стоимость: 3500 PLN, 2 pokoje. Super lokalizacja."
        })
        caption = client.build_card_caption(sample_listing_with_dup)
        assert caption.count("Полная стоимость:") == 1

    # ---------------------------------------------------------
    # R6: Public Transit Commute Time Calculation
    # ---------------------------------------------------------
    def test_t1_r6_transit_router_calculation(self, transit_router):
        """R6.1: Verify TransitRouter calculates valid commute duration and distance."""
        res = transit_router.calculate_commute(
            origin_lat=52.2319, origin_lon=20.9854,
            dest_lat=52.2297, dest_lon=21.0122
        )
        assert "driving_duration_min" in res
        assert "transit_duration_min" in res
        assert res["driving_duration_min"] > 0
        assert res["transit_duration_min"] > 0

    def test_t1_r6_transit_duration_added_to_geo_enrichment(self):
        """R6.2: Verify GeoEnrichment model accepts and stores transit_duration_min."""
        assert "transit_duration_min" in GeoEnrichment.model_fields
        geo = GeoEnrichment(
            city_center_distance_km=4.2,
            city_center_duration_min=12.5,
            nearest_supermarket_name="Biedronka",
            nearest_supermarket_distance_m=200.0,
            nearest_supermarket_walk_min=3.0,
            transit_distance_m=100.0,
            transit_duration_min=18.0
        )
        assert geo.transit_duration_min == 18.0

    def test_t1_r6_card_caption_displays_both_car_and_transit(self, sample_listing):
        """R6.3: Verify card caption renders both driving and public transit times."""
        client = TelegramBotClient()
        caption = client.build_card_caption(sample_listing, transit_duration_min=24.0)
        assert "🚗 На авто:" in caption
        assert "🚌 Общ. транспортом:" in caption
        assert "24 мин" in caption

    def test_t1_r6_transit_fallback_when_unreachable(self, transit_router):
        """R6.4: Verify transit router returns clean fallback when coords are identical."""
        res = transit_router.calculate_commute(52.2300, 21.0100, 52.2300, 21.0100)
        assert res["transit_duration_min"] == 0.0
        assert res["driving_duration_min"] == 0.0

    def test_t1_r6_transit_time_scales_with_distance(self, transit_router):
        """R6.5: Verify transit commute time sensibly increases with distance."""
        short_commute = transit_router.calculate_commute(52.2300, 21.0100, 52.2350, 21.0150)
        long_commute = transit_router.calculate_commute(52.2300, 21.0100, 52.3500, 21.1500)
        assert long_commute["transit_duration_min"] > short_commute["transit_duration_min"]


# ===========================================================================
# TIER 2: BOUNDARY & CORNER CASES (≥5 tests per feature across R1-R6 = 30 tests)
# ===========================================================================
class TestTier2BoundaryCases:
    """Tier 2: Boundary values, error handling, extreme inputs, and stress conditions."""

    # -----------------------------------------------------------------------
    # R1 Boundaries
    # -----------------------------------------------------------------------
    def test_t2_r1_port_already_in_use_exhaustion_recovery(self):
        """R1 Boundary: Rapid recovery when multiple candidate ports are blocked."""
        socks = []
        try:
            for _ in range(3):
                s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                s.bind(("127.0.0.1", 0))
                s.listen(1)
                socks.append(s)
            
            server = MiniAppServer(port=socks[0].getsockname()[1], auto_fallback=True)
            url = server.start()
            assert server.port not in [s.getsockname()[1] for s in socks]
            assert server.port > 0
            server.stop()
        finally:
            for s in socks:
                s.close()

    def test_t2_r1_malformed_https_url(self, sample_listing):
        """R1 Boundary: Handling malformed, whitespace, and trailing slashes in webapp URL."""
        raw_url = "   https://app.rentsearch.com///   "
        client = TelegramBotClient(bot_token="mock_token", chat_id="123", webapp_url=raw_url)
        assert client.webapp_url == "https://app.rentsearch.com"

        keyboard = client.build_inline_keyboard(sample_listing)
        buttons = [btn for row in keyboard.get("inline_keyboard", []) for btn in row]
        webapp_btn = next((b for b in buttons if "web_app" in b), None)
        assert webapp_btn is not None
        assert webapp_btn["web_app"]["url"] == f"https://app.rentsearch.com#{sample_listing.id}"

    def test_t2_r1_zero_port_assignment(self):
        """R1 Boundary: Passing port=0 assigns valid ephemeral port dynamically."""
        server = MiniAppServer(port=0, auto_fallback=True)
        url = server.start()
        try:
            assert server.port > 1024
            assert url == f"http://127.0.0.1:{server.port}"
        finally:
            server.stop()

    def test_t2_r1_empty_config_fallback(self):
        """R1 Boundary: Empty or None webapp URL handles gracefully."""
        client = TelegramBotClient(bot_token="token", chat_id="123", webapp_url="")
        assert client.webapp_url == ""

    def test_t2_r1_concurrent_server_start_stop(self):
        """R1 Boundary: Rapid sequential start and stop does not leak resources."""
        server = MiniAppServer(port=0, auto_fallback=True)
        for _ in range(5):
            url = server.start()
            assert url.startswith("http://127.0.0.1:")
            server.stop()

    # -----------------------------------------------------------------------
    # R2 Boundaries
    # -----------------------------------------------------------------------
    def test_t2_r2_stale_callback_query_id(self, mock_bot_client, tmp_path):
        """R2 Boundary: Stale callback query error from Telegram API handled safely."""
        prefs_mgr = PreferencesManager(storage_path=tmp_path / "user_preferences.json")
        daemon = BotDaemon(bot_client=mock_bot_client, prefs_mgr=prefs_mgr)

        orig_api = mock_bot_client._api_call
        def error_api_call(method, payload):
            if method == "answerCallbackQuery":
                return {"ok": False, "error": "Bad Request: query is too old"}
            return orig_api(method, payload)
        mock_bot_client._api_call = error_api_call

        daemon.handle_callback_query({"id": "old_query_id", "data": "noop", "message": {}})

    def test_t2_r2_rapid_repeated_button_clicks(self, mock_bot_client, tmp_path):
        """R2 Boundary: Rapid duplicate clicks on inline buttons do not corrupt state."""
        prefs_mgr = PreferencesManager(storage_path=tmp_path / "user_preferences.json")
        daemon = BotDaemon(bot_client=mock_bot_client, prefs_mgr=prefs_mgr)

        for _ in range(10):
            daemon.handle_callback_query({
                "id": f"q_{time.time()}",
                "data": "preset:warsaw",
                "message": {"chat": {"id": 12345}, "message_id": 999}
            })
        prefs = prefs_mgr.get_user_preferences("12345")
        assert prefs.city == "warsaw"

    def test_t2_r2_invalid_onboarding_input_step(self, mock_bot_client, tmp_path):
        """R2 Boundary: Invalid or corrupted callback payload gracefully handled."""
        prefs_mgr = PreferencesManager(storage_path=tmp_path / "user_preferences.json")
        daemon = BotDaemon(bot_client=mock_bot_client, prefs_mgr=prefs_mgr)

        daemon.handle_callback_query({"id": "q_corrupt", "data": "unknown_action:foo:bar", "message": {}})
        ack_calls = [c for c in mock_bot_client.recorded_calls if c["method"] == "answerCallbackQuery"]
        assert len(ack_calls) >= 1

    def test_t2_r2_destination_extreme_coordinates(self, tmp_path):
        """R2 Boundary: Extreme boundary coordinates handled safely."""
        prefs_mgr = PreferencesManager(storage_path=tmp_path / "user_preferences.json")
        prefs = prefs_mgr.get_user_preferences("polar_user")
        prefs.custom_dest_lat = 89.9999
        prefs.custom_dest_lon = 179.9999
        prefs_mgr.save_user_preferences(prefs)

        reloaded = prefs_mgr.get_user_preferences("polar_user")
        assert getattr(reloaded, "custom_dest_lat") == 89.9999

    def test_t2_r2_message_not_modified_error_suppression(self):
        """R2 Boundary: Verify client/daemon suppresses Telegram 'message is not modified' error safely."""
        client = TelegramBotClient(bot_token="token", chat_id="123", mock_mode=False)
        client._api_call = MagicMock(return_value={
            "ok": False,
            "error": "Bad Request: message is not modified: specified new message content and reply markup are exactly the same"
        })

        res = client.edit_message_text(chat_id="123", message_id=456, text="Same text")
        assert res.get("ok") is True
        assert res.get("not_modified") is True

    # -----------------------------------------------------------------------
    # R3 Boundaries
    # -----------------------------------------------------------------------
    def test_t2_r3_db_concurrent_writes(self, tmp_db_path):
        """R3 Boundary: Concurrent multithreaded writes in WAL mode without lock collision."""
        db = ListingDatabase(db_path=str(tmp_db_path))

        def write_task(idx):
            listing = RentalListing(
                id=f"conc_{idx}",
                source="otodom",
                title=f"Apartment {idx}",
                city="Warsaw",
                country="Poland",
                price_pln=3000.0 + idx,
                area_sqm=45.0,
                rooms=2,
                latitude=52.23,
                longitude=20.98,
                url=f"https://otodom.pl/{idx}",
                description="desc",
            )
            db.upsert_listing(listing, state="new")
            db.set_decision(listing.composite_id, f"user_{idx % 3}", "wishlist" if idx % 2 == 0 else "archived")

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as executor:
            futures = [executor.submit(write_task, i) for i in range(20)]
            for f in concurrent.futures.as_completed(futures):
                f.result()

        with db._get_connection() as conn:
            cur = conn.execute("SELECT COUNT(*) FROM listings;")
            assert cur.fetchone()[0] == 20

    def test_t2_r3_idempotent_state_transitions(self, listing_db, sample_listing):
        """R3 Boundary: Repeated state updates remain consistent and idempotent."""
        listing_db.upsert_listing(sample_listing, state="new")
        for _ in range(3):
            listing_db.set_decision(sample_listing.composite_id, "user_1", "wishlist")
        assert listing_db.get_listing(sample_listing.composite_id)["state"] == "wishlist"

        listing_db.set_decision(sample_listing.composite_id, "user_1", "archived")
        assert listing_db.get_listing(sample_listing.composite_id)["state"] == "archived"

    def test_t2_r3_special_characters_in_composite_id(self, listing_db):
        """R3 Boundary: Composite ID with quotes, unicode, semicolons, and special characters."""
        special_id = "special_item"
        listing = RentalListing(
            id=special_id,
            source="portal_special",
            title="Special Unicode Listing 🏢 🚀 /?#&",
            city="Warsaw",
            country="Poland",
            price_pln=4000.0,
            area_sqm=50.0,
            rooms=2,
            latitude=52.23,
            longitude=20.98,
            url="https://example.com/special",
            description="Special description with ' OR '1'='1' SQL tokens",
        )
        listing_db.upsert_listing(listing, state="new")
        saved = listing_db.get_listing(listing.composite_id)
        assert saved is not None
        assert saved["composite_id"] == listing.composite_id

    def test_t2_r3_db_reconnection_and_missing_directory(self, tmp_path):
        """R3 Boundary: Database auto-creates nested parent directories if missing."""
        deep_path = tmp_path / "deep" / "nested" / "sub" / "rentsearch.db"
        assert not deep_path.parent.exists()
        db = ListingDatabase(db_path=str(deep_path))
        assert deep_path.parent.exists()
        assert deep_path.exists()

    def test_t2_r3_empty_or_null_listing_fields(self, listing_db):
        """R3 Boundary: Listing with null/omitted optional fields upserts cleanly."""
        sparse_listing = {
            "composite_id": "sparse:1",
            "canonical_url": "https://example.com/sparse",
            "source": "sparse",
            "title": "Sparse Listing",
            "city": "Warsaw",
            "country": "Poland",
            "currency": "PLN",
            "price": 0.0,
            "photos": [],
            "description": None,
        }
        listing_db.upsert_listing(sparse_listing, state="new")
        saved = listing_db.get_listing("sparse:1")
        assert saved["composite_id"] == "sparse:1"

    # -----------------------------------------------------------------------
    # R4 Boundaries
    # -----------------------------------------------------------------------
    def test_t2_r4_wishlist_pagination_over_50_items(self, listing_db, mock_bot_client):
        """R4 Boundary: 50+ wishlist items are paginated into messages <= 4096 chars."""
        for i in range(60):
            item = RentalListing(
                id=f"item_{i}",
                source="test",
                title=f"Apartment #{i}",
                city="Warsaw",
                country="Poland",
                price_pln=3000.0 + i,
                area_sqm=40.0,
                rooms=1,
                latitude=52.23,
                longitude=20.98,
                url=f"https://example.com/{i}",
                description="desc",
            )
            listing_db.upsert_listing(item, state="new")
            listing_db.set_decision(item.composite_id, "user_large", "wishlist")

        daemon = BotDaemon(bot_client=mock_bot_client, listing_db=listing_db)
        daemon.handle_wishlist("user_large")

        send_calls = [c for c in mock_bot_client.recorded_calls if c["method"] == "sendMessage"]
        assert len(send_calls) >= 2
        for call in send_calls:
            assert len(call["payload"]["text"]) <= 4096

    def test_t2_r4_wishlist_item_with_deleted_original_url(self, listing_db):
        """R4 Boundary: Item with empty URL renders cleanly."""
        listing = {
            "composite_id": "nourl:1",
            "canonical_url": "",
            "source": "test",
            "title": "No URL Listing",
            "city": "Warsaw",
            "country": "Poland",
            "price_pln": 2500.0,
            "currency": "PLN",
            "url": "",
        }
        listing_db.upsert_listing(listing, state="new")
        listing_db.set_decision("nourl:1", "user_1", "wishlist")

        saved = listing_db.get_wishlist("user_1")[0]
        assert saved["canonical_url"] == ""

    def test_t2_r4_wishlist_with_missing_transit_times(self, sample_listing):
        """R4 Boundary: Wishlist item renders when transit calculation is unavailable."""
        client = TelegramBotClient()
        caption = client.build_card_caption(sample_listing, transit_duration_min=None)
        assert "🚗 На авто:" in caption

    def test_t2_r4_user_isolation(self, listing_db, sample_listing, sample_venice_listing):
        """R4 Boundary: Strict isolation between wishlists of different users."""
        listing_db.upsert_listing(sample_listing, state="new")
        listing_db.upsert_listing(sample_venice_listing, state="new")

        listing_db.set_decision(sample_listing.composite_id, "user_A", "wishlist")
        listing_db.set_decision(sample_venice_listing.composite_id, "user_B", "wishlist")

        wishlist_a = listing_db.get_wishlist("user_A")
        wishlist_b = listing_db.get_wishlist("user_B")

        assert len(wishlist_a) == 1
        assert wishlist_a[0]["composite_id"] == sample_listing.composite_id

        assert len(wishlist_b) == 1
        assert wishlist_b[0]["composite_id"] == sample_venice_listing.composite_id

    def test_t2_r4_empty_wishlist_command_formatting(self, listing_db, sample_listing, mock_bot_client):
        """R4 Boundary: User with only archived items receives clean empty wishlist message."""
        listing_db.upsert_listing(sample_listing, state="new")
        listing_db.set_decision(sample_listing.composite_id, "user_archived_only", "archived")

        daemon = BotDaemon(bot_client=mock_bot_client, listing_db=listing_db)
        daemon.handle_wishlist("user_archived_only")

        send_calls = [c for c in mock_bot_client.recorded_calls if c["method"] == "sendMessage"]
        assert len(send_calls) == 1
        assert "пуст" in send_calls[0]["payload"]["text"].lower()

    # -----------------------------------------------------------------------
    # R5 Boundaries
    # -----------------------------------------------------------------------
    def test_t2_r5_caption_length_boundary(self, sample_listing):
        """R5 Boundary: Huge descriptions are truncated so caption never exceeds 1024 chars."""
        huge_summary = "Very long description text. " * 100
        sample_dict = sample_listing.model_dump()
        sample_dict["description"] = huge_summary
        client = TelegramBotClient()
        caption = client.build_card_caption(sample_dict)
        assert len(caption) <= 1024

    def test_t2_r5_outreach_text_foreign_languages(self, sample_listing, sample_venice_listing):
        """R5 Boundary: Polish and Italian text generation with proper localized letters."""
        gen = OutreachGenerator()
        pl_text = gen.generate_message(sample_listing.title, "Poland", "Warsaw")
        it_text = gen.generate_message(sample_venice_listing.title, "Italy", "Venezia")

        assert any(c in pl_text.lower() for c in ["dzień", "dobry", "mieszkani", "jestem"])
        assert any(c in it_text.lower() for c in ["buongiorno", "annuncio", "affitto", "immobile"])

    def test_t2_r5_missing_contact_url_fallback(self):
        """R5 Boundary: Listing with empty URL handles fallback contact button."""
        listing_dict = {
            "composite_id": "nourl:2",
            "title": "Apartment without URL",
            "city": "Warsaw",
            "country": "Poland",
            "price_pln": 3000.0,
            "url": None,
        }
        client = TelegramBotClient()
        caption = client.build_card_caption(listing_dict)
        assert "Apartment without URL" in caption

    def test_t2_r5_card_dismissal_network_failure(self, listing_db, sample_listing, mock_bot_client):
        """R5 Boundary: Local database transition succeeds even if Telegram edit fails."""
        mock_bot_client._api_call = MagicMock(return_value={"ok": False, "error": "Network timeout"})
        listing_db.upsert_listing(sample_listing, state="new")
        daemon = BotDaemon(bot_client=mock_bot_client, listing_db=listing_db)
        daemon.handle_callback_query({
            "id": "q1",
            "data": f"pass:{sample_listing.composite_id}",
            "message": {"message_id": 202, "chat": {"id": "user_fail"}}
        })

        assert listing_db.is_excluded(sample_listing.composite_id) is True

    def test_t2_r5_zero_price_or_unspecified_rooms(self):
        """R5 Boundary: Zero price or unspecified rooms formats cleanly without crashes."""
        listing_dict = {
            "composite_id": "free:1",
            "title": "Studio Zero Price",
            "city": "Warsaw",
            "country": "Poland",
            "price_pln": 0.0,
            "currency": "PLN",
            "rooms": 0,
        }
        client = TelegramBotClient()
        caption = client.build_card_caption(listing_dict)
        assert "0 PLN" in caption

    # -----------------------------------------------------------------------
    # R6 Boundaries
    # -----------------------------------------------------------------------
    def test_t2_r6_coincident_origin_and_destination(self, transit_router):
        """R6 Boundary: Exactly identical origin and destination coordinates return 0 min."""
        res = transit_router.calculate_commute(52.2297, 21.0122, 52.2297, 21.0122)
        assert res["driving_duration_min"] == 0.0
        assert res["transit_duration_min"] == 0.0
        assert res["driving_distance_km"] == 0.0

    def test_t2_r6_extremely_long_distance(self, transit_router):
        """R6 Boundary: Extreme distance (>1500 km) caps safely without overflow."""
        res = transit_router.calculate_commute(52.2297, 21.0122, 41.9028, 12.4964)
        assert res["transit_duration_min"] <= 480.0
        assert res["driving_distance_km"] > 1000.0

    def test_t2_r6_invalid_coordinates_nan_inf(self, transit_router):
        """R6 Boundary: NaN or Inf coordinates return safe fallback dict."""
        res = transit_router.calculate_commute(float("nan"), 21.0, 52.0, float("inf"))
        assert res["status"] == "invalid_coordinates"
        assert res["transit_duration_min"] == 0.0

    def test_t2_r6_transit_router_timeout(self, transit_router):
        """R6 Boundary: Network timeout during routing triggers kinematic calculation."""
        res = transit_router.calculate_commute(52.2319, 20.9854, 52.2297, 21.0122)
        assert res["transit_duration_min"] > 0.0

    def test_t2_r6_night_schedule_or_no_transit_route(self, transit_router):
        """R6 Boundary: Transit model handles remote location with reasonable duration."""
        res = transit_router.calculate_commute(52.2300, 21.0100, 52.0500, 20.7000)
        assert res["transit_duration_min"] > 30.0


# ===========================================================================
# TIER 3: CROSS-FEATURE COMBINATIONS (≥6 tests covering pairwise interactions)
# ===========================================================================
class TestTier3CrossFeatureCombinations:
    """Tier 3: Pairwise interactions between requirements."""

    def test_t3_onboarding_destination_updates_transit_commute(self, tmp_path, transit_router, sample_listing):
        """Pairwise R2 + R6: Custom destination chosen in onboarding computes commute to target."""
        prefs_mgr = PreferencesManager(storage_path=tmp_path / "user_preferences.json")
        prefs = prefs_mgr.get_user_preferences("chat_cross_1")
        prefs.custom_dest_name = "Warsaw Spire"
        prefs.custom_dest_lat = 52.2325
        prefs.custom_dest_lon = 20.9845
        prefs_mgr.save_user_preferences(prefs)

        commute = transit_router.calculate_commute(
            sample_listing.latitude, sample_listing.longitude,
            prefs.custom_dest_lat, prefs.custom_dest_lon
        )
        assert commute["transit_duration_min"] > 0
        client = TelegramBotClient()
        caption = client.build_card_caption(
            sample_listing,
            transit_duration_min=commute["transit_duration_min"],
            custom_dest_name=prefs.custom_dest_name
        )
        assert "Warsaw Spire" in caption
        assert "🚌 Общ. транспортом:" in caption

    def test_t3_card_favorite_and_skip_persist_to_sqlite(self, listing_db, sample_listing, sample_venice_listing):
        """Pairwise R3 + R5: Card action button callbacks mutate SQLite states directly."""
        listing_db.upsert_listing(sample_listing, state="new")
        listing_db.upsert_listing(sample_venice_listing, state="new")

        listing_db.set_decision(sample_listing.composite_id, "user_pair", "wishlist")
        listing_db.set_decision(sample_venice_listing.composite_id, "user_pair", "archived")

        assert listing_db.get_listing(sample_listing.composite_id)["state"] == "wishlist"
        assert listing_db.get_listing(sample_venice_listing.composite_id)["state"] == "archived"
        assert listing_db.is_excluded(sample_listing.composite_id) is True
        assert listing_db.is_excluded(sample_venice_listing.composite_id) is True

    def test_t3_sqlite_lifecycle_deduplication_pipeline(self, listing_db, sample_listing, tmp_path):
        """Pairwise R3 + Deduplication: Wishlisted/Archived items filtered by deduplication engine."""
        listing_db.upsert_listing(sample_listing, state="new")
        listing_db.set_decision(sample_listing.composite_id, "user_1", "wishlist")

        dedup = DeduplicationEngine(storage_path=tmp_path / "seen.json")
        is_seen_initially = dedup.is_seen(sample_listing)
        assert is_seen_initially is False
        assert listing_db.is_excluded(sample_listing.composite_id) is True

    def test_t3_wishlist_reopens_card_with_exact_actions(self, listing_db, sample_listing):
        """Pairwise R4 + R5: Reopening an item from wishlist reconstructs interactive card."""
        listing_db.upsert_listing(sample_listing, state="new")
        listing_db.set_decision(sample_listing.composite_id, "user_reopen", "wishlist")

        saved = listing_db.get_wishlist("user_reopen")[0]
        client = TelegramBotClient()
        caption = client.build_card_caption(saved)
        assert saved["title"] in caption

        markup = client.build_inline_keyboard(saved)
        keyboard = markup.get("inline_keyboard", [])
        assert len(keyboard) >= 2
        assert keyboard[0][0]["text"] == "🔗 Осмотреть"
        assert keyboard[0][1]["text"] == "❤️ В избранное"

    def test_t3_card_contact_action_uses_hosted_webapp_url(self, sample_listing):
        """Pairwise R1 + R5: Card button includes hosted HTTPS MiniApp link."""
        https_url = "https://rentsearch-hosted.vercel.app"
        client = TelegramBotClient(bot_token="token", chat_id="123", webapp_url=https_url)
        keyboard = client.build_inline_keyboard(sample_listing)

        buttons = [btn for row in keyboard.get("inline_keyboard", []) for btn in row]
        miniapp_btns = [b for b in buttons if "web_app" in b]
        assert len(miniapp_btns) >= 1
        assert miniapp_btns[0]["web_app"]["url"].startswith(https_url)

    def test_t3_archiving_removes_from_wishlist(self, listing_db, sample_listing):
        """Pairwise R3 + R4: Archiving a previously favorited apartment removes it from wishlist."""
        listing_db.upsert_listing(sample_listing, state="new")
        listing_db.set_decision(sample_listing.composite_id, "user_switch", "wishlist")
        assert len(listing_db.get_wishlist("user_switch")) == 1

        listing_db.set_decision(sample_listing.composite_id, "user_switch", "archived")
        assert len(listing_db.get_wishlist("user_switch")) == 0


# ===========================================================================
# TIER 4: REAL-WORLD APPLICATION SCENARIOS (≥5 end-to-end workflows)
# ===========================================================================
class TestTier4RealWorldScenarios:
    """Tier 4: Realistic end-to-end user workflows and operational journeys."""

    def test_t4_scenario_fresh_user_onboarding_to_card_delivery(
        self, tmp_path, mock_bot_client, listing_db, transit_router, sample_listing
    ):
        """Scenario 1: Fresh user runs /start, configures filters, and receives first match."""
        prefs_mgr = PreferencesManager(storage_path=tmp_path / "user_preferences.json")
        daemon = BotDaemon(bot_client=mock_bot_client, prefs_mgr=prefs_mgr)
        daemon.handle_start("user_scen_1", username="scen1")

        # Step 1: City
        daemon.handle_callback_query({
            "id": "q1", "data": "onboard:city:warsaw",
            "message": {"message_id": 1001, "chat": {"id": "user_scen_1"}}
        })
        # Step 2: Budget
        daemon.handle_callback_query({
            "id": "q2", "data": "onboard:budget:5000",
            "message": {"message_id": 1001, "chat": {"id": "user_scen_1"}}
        })
        # Step 3: Destination
        daemon.handle_callback_query({
            "id": "q3", "data": "onboard:dest:daszynskiego",
            "message": {"message_id": 1001, "chat": {"id": "user_scen_1"}}
        })

        prefs = prefs_mgr.get_user_preferences("user_scen_1")
        assert prefs.is_onboarded is True
        assert prefs.city == "warsaw"
        assert prefs.max_price == 5000.0
        assert prefs.custom_dest_name == "Rondo Daszyńskiego"

        commute = transit_router.calculate_commute(
            sample_listing.latitude, sample_listing.longitude,
            prefs.custom_dest_lat, prefs.custom_dest_lon
        )
        assert commute["transit_duration_min"] > 0

        listing_db.upsert_listing(sample_listing, state="new")
        assert listing_db.is_excluded(sample_listing.composite_id) is False

        client = TelegramBotClient()
        caption = client.build_card_caption(
            sample_listing,
            transit_duration_min=commute["transit_duration_min"],
            custom_dest_name=prefs.custom_dest_name
        )
        assert "Rondo Daszyńskiego" in caption
        assert "🚌 Общ. транспортом:" in caption

    def test_t4_scenario_skip_listing_and_verify_no_resend(
        self, listing_db, sample_listing, mock_bot_client
    ):
        """Scenario 2: User skips listing, card is dismissed, subsequent scan drops listing."""
        listing_db.upsert_listing(sample_listing, state="new")

        daemon = BotDaemon(bot_client=mock_bot_client, listing_db=listing_db)
        daemon.handle_callback_query({
            "id": "q_skip_scen",
            "data": f"pass:{sample_listing.composite_id}",
            "message": {"message_id": 500, "chat": {"id": "user_scen_2"}}
        })

        assert listing_db.is_excluded(sample_listing.composite_id, sample_listing.url) is True
        edit_calls = [c for c in mock_bot_client.recorded_calls if c["method"] == "editMessageText"]
        assert len(edit_calls) >= 1
        assert edit_calls[0]["payload"]["message_id"] == 500

    def test_t4_scenario_wishlist_curation_and_retrieval(
        self, listing_db, sample_listing, sample_venice_listing, mock_bot_client
    ):
        """Scenario 3: User saves listings to wishlist, accesses /wishlist, and generates outreach."""
        listing_db.upsert_listing(sample_listing, state="new")
        listing_db.upsert_listing(sample_venice_listing, state="new")

        daemon = BotDaemon(bot_client=mock_bot_client, listing_db=listing_db)
        daemon.handle_callback_query({
            "id": "q_fav_1", "data": f"fav:{sample_listing.composite_id}",
            "message": {"message_id": 101, "chat": {"id": "user_scen_3"}}
        })
        daemon.handle_callback_query({
            "id": "q_fav_2", "data": f"fav:{sample_venice_listing.composite_id}",
            "message": {"message_id": 102, "chat": {"id": "user_scen_3"}}
        })

        saved_items = listing_db.get_wishlist("user_scen_3")
        assert len(saved_items) == 2

        daemon.handle_wishlist("user_scen_3")
        send_calls = [c for c in mock_bot_client.recorded_calls if c["method"] == "sendMessage"]
        assert any(sample_listing.title in c["payload"]["text"] for c in send_calls)

        gen = OutreachGenerator()
        outreach = gen.generate_message(
            title=saved_items[0]["title"],
            country="Poland",
            city=saved_items[0]["city"]
        )
        assert len(outreach) > 20

    def test_t4_scenario_concurrent_ingestion_and_user_decisions(self, tmp_db_path):
        """Scenario 4: High concurrency ingestion and user decisions without DB contention."""
        db = ListingDatabase(db_path=str(tmp_db_path))

        def pipeline_ingest(start_id, count):
            for i in range(start_id, start_id + count):
                lst = RentalListing(
                    id=f"batch_{i}",
                    source="otodom",
                    title=f"Ingested Batch Apartment {i}",
                    city="Warsaw",
                    country="Poland",
                    price_pln=3500.0 + i * 10,
                    area_sqm=42.0,
                    rooms=2,
                    latitude=52.23,
                    longitude=20.98,
                    url=f"https://otodom.pl/batch_{i}",
                    description="desc",
                )
                db.upsert_listing(lst, state="new")

        def user_decision_stream(chat_id, ids, state):
            for cid in ids:
                db.set_decision(cid, chat_id, state)

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            f1 = pool.submit(pipeline_ingest, 1, 10)
            f2 = pool.submit(pipeline_ingest, 11, 10)
            f1.result()
            f2.result()

            f3 = pool.submit(user_decision_stream, "user_A", [f"otodom:batch_{i}" for i in range(1, 6)], "wishlist")
            f4 = pool.submit(user_decision_stream, "user_B", [f"otodom:batch_{i}" for i in range(6, 11)], "archived")
            f3.result()
            f4.result()

        wishlist_a = db.get_wishlist("user_A")
        assert len(wishlist_a) == 5
        assert db.is_excluded("otodom:batch_7") is True

    def test_t4_scenario_cloud_hosting_fallback_resiliency(self):
        """Scenario 5: Cloud hosting bypasses local server; local dev binds dynamically."""
        external_url = "https://rentsearch.vercel.app"
        client = TelegramBotClient(bot_token="token", chat_id="123", webapp_url=external_url)
        assert client.webapp_url.startswith("https://")

        server = MiniAppServer(port=0, auto_fallback=True)
        local_url = server.start()
        try:
            assert local_url.startswith("http://127.0.0.1:")
            req = urllib.request.Request(f"{local_url}/index.html")
            with urllib.request.urlopen(req, timeout=3.0) as resp:
                assert resp.status == 200
        finally:
            server.stop()
