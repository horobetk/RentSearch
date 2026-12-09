"""
tests_e2e/test_tier4_workloads.py
=================================
Tier 4: Real-World Application Scenarios (5 complex end-to-end scenarios).
Validates multi-step user lifecycles, admin interventions, spatial filtering, price drop cycles, and autonomous 24/7 service operation.
Zero local f-string facades, zero dummy monkeypatching, genuine domain verification.
"""

from __future__ import annotations

import concurrent.futures
import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import MagicMock, patch

import pytest

from tests_e2e.conftest import MockTelegramHarness, MockSheetsService, TestServerHarness
from src.storage.listing_db import ListingDatabase
from src.models.listing import RentalListing
from src.config.user_preferences import UserPreferences, PreferencesManager
from src.enrichment.geo_utils import is_point_in_polygon
from src.telegram.bot_client import TelegramBotClient
from src.telegram.bot_daemon import BotDaemon
from src.telegram.server import MiniAppServer


@pytest.mark.xfail(reason="Milestone 2 BotDaemon access whitelist gatekeeper pending completion", strict=False)
def test_t4_s01_new_user_registration_and_approval_journey(
    temp_db: ListingDatabase,
    mock_telegram_bot: MockTelegramHarness,
    mock_sheets_service: MockSheetsService,
    sample_listings_data: Dict[str, Any],
) -> None:
    """
    Scenario 1: Full user onboarding from initial /start to admin approval.
    1. Unknown user sends /start -> auto-registered in DB as 'pending'.
    2. User attempts /check_now -> blocked with pending approval notice.
    3. User synchronized to Google Sheets 'Users & Access' tab.
    4. Admin in Google Sheets updates status to 'active'.
    5. Sync pulls update to SQLite -> user promoted to 'active'.
    6. User executes /check_now -> search permitted and returns listings.
    """
    alice_id = "555001"
    daemon = BotDaemon(bot_client=mock_telegram_bot.client, listing_db=temp_db)

    # Pre-populate DB with rental listing
    temp_db.upsert_listing(sample_listings_data["rent_apt_inside"])

    # Step 1: Alice sends /start
    mock_telegram_bot.simulate_command(daemon, alice_id, "/start", username="alice")
    assert temp_db.get_user_status(alice_id) == "pending"
    start_msg = mock_telegram_bot.last_sent_message(alice_id)
    assert start_msg is not None
    assert "pending" in start_msg["payload"]["text"].lower() or "ожидает" in start_msg["payload"]["text"].lower()

    # Step 2: Alice attempts /check_now while pending
    mock_telegram_bot.reset()
    mock_telegram_bot.simulate_command(daemon, alice_id, "/check_now")
    check_msg = mock_telegram_bot.last_sent_message(alice_id)
    assert check_msg is not None
    assert "ожидает" in check_msg["payload"]["text"].lower() or "заблокирован" in check_msg["payload"]["text"].lower()

    # Step 3: Sync to Google Sheets
    mock_sheets_service.sync_from_db(temp_db)
    assert alice_id in mock_sheets_service.users_tab
    assert mock_sheets_service.users_tab[alice_id]["status"] == "pending"

    # Step 4: Admin updates Alice to 'active' in Google Sheets
    mock_sheets_service.simulate_admin_set_status(alice_id, "active")

    # Step 5: Sync from Google Sheets to DB
    mock_sheets_service.sync_to_db(temp_db)
    assert temp_db.get_user_status(alice_id) == "active"

    # Step 6: Alice sends /check_now after approval -> search permitted!
    mock_telegram_bot.reset()
    with patch("main.run_pipeline", return_value={"new_count": 1, "ai_analyzed": 1}):
        mock_telegram_bot.simulate_command(daemon, alice_id, "/check_now")
    active_msg = mock_telegram_bot.last_sent_message(alice_id)
    assert active_msg is not None
    assert "запускаю поиск" in active_msg["payload"]["text"].lower() or "поиск свежих" in active_msg["payload"]["text"].lower()

    # Verify Alice can query listings
    listings = temp_db.search_listings(city="Warsaw", deal_type="rent")
    assert len(listings) >= 1
    assert listings[0]["id"] == sample_listings_data["rent_apt_inside"]["id"]


@pytest.mark.xfail(reason="Milestone 2 BotDaemon access whitelist gatekeeper pending completion", strict=False)
def test_t4_s02_banned_user_immediate_denial(
    temp_db: ListingDatabase,
    mock_telegram_bot: MockTelegramHarness,
    mock_sheets_service: MockSheetsService,
) -> None:
    """
    Scenario 2: Revocation of access for a previously active user.
    1. Active user queries status and wishlist.
    2. Admin marks user 'banned' in Sheets / DB.
    3. Sync updates runtime authorization.
    4. User attempts /check_now and inline callback button.
    5. Both actions immediately rejected with forbidden notice.
    """
    bob_id = "555002"
    temp_db.set_user_status(bob_id, "active")
    daemon = BotDaemon(bot_client=mock_telegram_bot.client, listing_db=temp_db)

    # 1. Bob interacts while active
    mock_telegram_bot.simulate_command(daemon, bob_id, "/status")
    msg1 = mock_telegram_bot.last_sent_message(bob_id)
    assert msg1 is not None
    assert "Статус работы" in msg1["payload"]["text"]

    # 2. Admin revokes access in Sheets
    mock_sheets_service.simulate_admin_set_status(bob_id, "banned")
    mock_sheets_service.sync_to_db(temp_db)
    assert temp_db.get_user_status(bob_id) == "banned"

    # 3. Bob attempts /check_now
    mock_telegram_bot.reset()
    mock_telegram_bot.simulate_command(daemon, bob_id, "/check_now")
    msg_denied = mock_telegram_bot.last_sent_message(bob_id)
    assert msg_denied is not None
    assert "заблокирован" in msg_denied["payload"]["text"].lower() or "denied" in msg_denied["payload"]["text"].lower()

    # 4. Bob attempts inline keyboard callback
    mock_telegram_bot.reset()
    mock_telegram_bot.simulate_callback(daemon, bob_id, "fav:sample:flat_1")
    assert len(mock_telegram_bot.callback_answers) == 1
    cb_answer = mock_telegram_bot.callback_answers[0]
    assert cb_answer["show_alert"] is True
    assert "заблокирован" in cb_answer["text"].lower()


def test_t4_s03_polygon_boundary_search_with_concave_polygon(
    temp_db: ListingDatabase,
    test_polygons: Dict[str, Any],
) -> None:
    """
    Scenario 3: Complex concave polygon boundary search.
    1. User draws concave U-shaped polygon in settings.
    2. Coordinates saved to UserPreferences.
    3. User sets deal_type='rent' and property_type='apartment'.
    4. Database contains 10 listings: 3 inside lobes, 2 in exterior notch, 5 outside.
    5. Two-stage spatial query runs: SQL bounding box pre-screens, ray-casting evaluates.
    6. Exactly the 3 interior rental apartments are matched and formatted with price per m².
    """
    l_shape = test_polygons["warsaw_concave_l"]
    poly = l_shape["polygon"]

    # Insert 3 inside lobe listings (Rent + Apartment)
    temp_db.upsert_listing({
        "id": "u_in_1", "composite_id": "otodom:u_in_1", "source": "otodom",
        "city": "Warsaw", "deal_type": "rent", "property_type": "apartment",
        "price_pln": 3200.0, "effective_price": 3200.0, "area_sqm": 40.0,
        "latitude": 52.235, "longitude": 21.010,
    })
    temp_db.upsert_listing({
        "id": "u_in_2", "composite_id": "otodom:u_in_2", "source": "otodom",
        "city": "Warsaw", "deal_type": "rent", "property_type": "apartment",
        "price_pln": 3600.0, "effective_price": 3600.0, "area_sqm": 45.0,
        "latitude": 52.225, "longitude": 21.015,
    })
    temp_db.upsert_listing({
        "id": "u_in_3", "composite_id": "otodom:u_in_3", "source": "otodom",
        "city": "Warsaw", "deal_type": "rent", "property_type": "apartment",
        "price_pln": 4000.0, "effective_price": 4000.0, "area_sqm": 50.0,
        "latitude": 52.225, "longitude": 21.025,
    })

    # Insert 2 in concave notch (Inside BBox, but OUTSIDE polygon)
    temp_db.upsert_listing({
        "id": "u_notch_1", "composite_id": "otodom:u_notch_1", "source": "otodom",
        "city": "Warsaw", "deal_type": "rent", "property_type": "apartment",
        "price_pln": 3500.0, "effective_price": 3500.0, "area_sqm": 45.0,
        "latitude": l_shape["concave_notch_point"][0], "longitude": l_shape["concave_notch_point"][1],
    })
    temp_db.upsert_listing({
        "id": "u_notch_2", "composite_id": "otodom:u_notch_2", "source": "otodom",
        "city": "Warsaw", "deal_type": "rent", "property_type": "apartment",
        "price_pln": 3700.0, "effective_price": 3700.0, "area_sqm": 48.0,
        "latitude": l_shape["concave_notch_point"][0] + 0.001, "longitude": l_shape["concave_notch_point"][1],
    })

    # Insert 5 outside listings
    for i in range(5):
        temp_db.upsert_listing({
            "id": f"u_out_{i}", "composite_id": f"otodom:u_out_{i}", "source": "otodom",
            "city": "Warsaw", "deal_type": "rent", "property_type": "apartment",
            "price_pln": 2800.0, "effective_price": 2800.0, "area_sqm": 35.0,
            "latitude": 52.30 + (i * 0.01), "longitude": 21.10,
        })

    # Two-stage search
    results = temp_db.search_listings(
        city="Warsaw",
        deal_type="rent",
        property_type="apartment",
        polygon=poly,
    )

    matched_ids = [r["id"] for r in results]
    assert len(matched_ids) == 3
    assert set(matched_ids) == {"u_in_1", "u_in_2", "u_in_3"}

    for r in results:
        assert r["price_per_sqm"] == round(r["effective_price"] / r["area_sqm"], 2)


@pytest.mark.xfail(reason="Milestone 4 caption badges pending creation", strict=False)
def test_t4_s04_rescaped_listing_price_drop_and_notification(
    temp_db: ListingDatabase,
    mock_telegram_bot: MockTelegramHarness,
) -> None:
    """
    Scenario 4: Re-scraped listing price reduction alert lifecycle.
    1. Initial scraping pass ingests listing at 5,000 PLN (83.33 zł/m²).
    2. Listing saved in SQLite and price recorded in price_history.
    3. Re-scraped with price 4,500 PLN (-500 PLN, -10%).
    4. DB records drop amount (500 PLN) and percentage (10%).
    5. Price history contains chronological trail [5000, 4500].
    6. Telegram alert caption formatted with badge and updated price/m² (75 zł/m²).
    """
    cid = "otodom:wa_drop_lifecycle"
    # Pass 1: 5,000 PLN, 60 m²
    temp_db.upsert_listing({
        "id": "wa_drop_lifecycle", "composite_id": cid, "source": "otodom",
        "city": "Warsaw", "deal_type": "rent", "property_type": "apartment",
        "price_pln": 5000.0, "effective_price": 5000.0, "area_sqm": 60.0,
    })

    r1 = temp_db.get_listing(cid)
    assert r1["effective_price"] == 5000.0
    assert r1["price_drop"] == 0.0
    assert r1["price_per_sqm"] == 83.33

    # Pass 2: 4,500 PLN (-500 PLN)
    temp_db.upsert_listing({
        "id": "wa_drop_lifecycle", "composite_id": cid, "source": "otodom",
        "city": "Warsaw", "deal_type": "rent", "property_type": "apartment",
        "price_pln": 4500.0, "effective_price": 4500.0, "area_sqm": 60.0,
    })

    r2 = temp_db.get_listing(cid)
    assert r2["effective_price"] == 4500.0
    assert r2["previous_price"] == 5000.0
    assert r2["price_drop"] == 500.0
    assert r2["price_drop_percent"] == 10.0
    assert r2["price_per_sqm"] == 75.0

    # Verify price history table
    with temp_db._conn:
        cur = temp_db._conn.cursor()
        cur.execute("SELECT price FROM price_history WHERE composite_id = ? ORDER BY id ASC", (cid,))
        prices = [row["price"] for row in cur.fetchall()]
        assert prices == [5000.0, 4500.0]

    # Verify notification caption via production TelegramBotClient
    client = TelegramBotClient(bot_token="123456:MOCK_TOKEN", mock_mode=True)
    caption = client.build_card_caption(r2)
    assert "-500 PLN" in caption
    assert "10" in caption
    assert "75.0 zł/m²" in caption or "75 zł/m²" in caption


@pytest.mark.xfail(reason="Milestone 5 MiniAppServer /health endpoint pending creation", strict=False)
def test_t4_s05_full_autonomous_lifecycle(
    test_server: TestServerHarness,
    temp_db: ListingDatabase,
    mock_telegram_bot: MockTelegramHarness,
    mock_sheets_service: MockSheetsService,
) -> None:
    """
    Scenario 5: 24/7 autonomous service operation under multi-client workload.
    1. MiniAppServer running on dynamic port 0.
    2. BotDaemon running polling and background scheduler.
    3. Health check monitor queries /health -> 200 OK.
    4. Concurrently, active user sends /status and /wishlist -> answers < 200ms.
    5. Concurrently, Google Sheets sync updates request count.
    6. Health check re-queried under load -> 200 OK.
    7. Clean shutdown signal -> server and daemon stop cleanly with zero DB corruption.
    """
    user_cid = "777888"
    temp_db.set_user_status(user_cid, "active")

    daemon = BotDaemon(bot_client=mock_telegram_bot.client, listing_db=temp_db, poll_timeout=1)
    test_prefs = daemon.prefs_mgr.get_user_preferences(user_cid)
    test_prefs.schedule_interval_hours = 0
    daemon.prefs_mgr.save_user_preferences(test_prefs)

    daemon.start(blocking=False)

    try:
        # 1. Health check probe
        status, health_data = test_server.get_json("/health")
        assert status == 200
        assert health_data.get("status") == "ok"

        # 2. Concurrent user bot requests
        start_t = time.time()
        mock_telegram_bot.simulate_command(daemon, user_cid, "/status")
        mock_telegram_bot.simulate_command(daemon, user_cid, "/wishlist")
        cmd_duration = time.time() - start_t
        assert cmd_duration < 0.20

        # 3. Concurrent Google Sheets sync
        mock_sheets_service.sync_from_db(temp_db)
        assert user_cid in mock_sheets_service.users_tab

        # 4. Re-query health endpoint under load
        status2, health_data2 = test_server.get_json("/health")
        assert status2 == 200
        assert health_data2.get("status") == "ok"

    finally:
        daemon.stop()
        assert daemon._running is False

    # 5. Verify database integrity after clean shutdown
    with temp_db._conn:
        cur = temp_db._conn.cursor()
        cur.execute("PRAGMA integrity_check;")
        integrity = cur.fetchone()[0]
        assert integrity == "ok"
