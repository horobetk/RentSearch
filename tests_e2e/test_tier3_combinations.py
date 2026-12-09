"""
tests_e2e/test_tier3_combinations.py
====================================
Tier 3: Cross-Feature Combination Tests (16 tests total).
Validates multi-feature interactions, pairwise intersections, concurrent lifecycles, and combined constraints.
Zero local f-string facades, zero dummy monkeypatching, genuine domain verification.
"""

from __future__ import annotations

import concurrent.futures
import json
import math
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
from src.telegram.bot_client import TelegramBotClient
from src.telegram.bot_daemon import BotDaemon
from src.telegram.server import MiniAppServer


@pytest.mark.xfail(reason="Milestone 2 BotDaemon access whitelist gatekeeper pending completion", strict=False)
def test_t3_c01_access_whitelist_plus_polygon_filter(
    temp_db: ListingDatabase,
    mock_telegram_bot: MockTelegramHarness,
    test_polygons: Dict[str, Any],
) -> None:
    """Pending user cannot perform polygon search; once approved to active, polygon search executes."""
    cid = "user_c01"
    temp_db.set_user_status(cid, "pending")
    daemon = BotDaemon(bot_client=mock_telegram_bot.client, listing_db=temp_db)

    # 1. While pending: search blocked
    mock_telegram_bot.simulate_command(daemon, cid, "/check_now")
    msg = mock_telegram_bot.last_sent_message(cid)
    assert msg is not None
    assert "ожидает" in msg["payload"]["text"].lower() or "заблокирован" in msg["payload"]["text"].lower()

    # 2. Approved to active: polygon search permitted and returns interior listing
    temp_db.set_user_status(cid, "active")
    poly_data = test_polygons["warsaw_center_rect"]
    temp_db.upsert_listing({
        "id": "c01_in", "city": "Warsaw", "latitude": poly_data["inside_point"][0],
        "longitude": poly_data["inside_point"][1], "price_pln": 3200.0, "deal_type": "rent",
    })
    temp_db.upsert_listing({
        "id": "c01_out", "city": "Warsaw", "latitude": poly_data["outside_point_north"][0],
        "longitude": poly_data["outside_point_north"][1], "price_pln": 3200.0, "deal_type": "rent",
    })

    results = temp_db.search_listings(polygon=poly_data["polygon"])
    assert len(results) == 1
    assert results[0]["id"] == "c01_in"


def test_t3_c02_deal_type_and_property_type_matrix(
    temp_db: ListingDatabase,
    sample_listings_data: Dict[str, Any],
) -> None:
    """Exhaustive 2x2 matrix filtering: (Rent, Apt), (Rent, House), (Buy, Apt), (Buy, House)."""
    temp_db.upsert_listing(sample_listings_data["rent_apt_inside"])
    temp_db.upsert_listing(sample_listings_data["buy_apt_inside"])
    temp_db.upsert_listing(sample_listings_data["rent_house_inside"])
    temp_db.upsert_listing(sample_listings_data["buy_house_inside"])

    r_rent_apt = temp_db.search_listings(deal_type="rent", property_type="apartment")
    assert len(r_rent_apt) == 1
    assert r_rent_apt[0]["id"] == sample_listings_data["rent_apt_inside"]["id"]

    r_buy_apt = temp_db.search_listings(deal_type="buy", property_type="apartment")
    assert len(r_buy_apt) == 1
    assert r_buy_apt[0]["id"] == sample_listings_data["buy_apt_inside"]["id"]

    r_rent_house = temp_db.search_listings(deal_type="rent", property_type="house")
    assert len(r_rent_house) == 1
    assert r_rent_house[0]["id"] == sample_listings_data["rent_house_inside"]["id"]

    r_buy_house = temp_db.search_listings(deal_type="buy", property_type="house")
    assert len(r_buy_house) == 1
    assert r_buy_house[0]["id"] == sample_listings_data["buy_house_inside"]["id"]


def test_t3_c03_polygon_filter_plus_deal_type_and_property_type(
    temp_db: ListingDatabase,
    sample_listings_data: Dict[str, Any],
    test_polygons: Dict[str, Any],
) -> None:
    """3-way intersection: spatial polygon containment + deal_type='rent' + property_type='apartment'."""
    poly = test_polygons["warsaw_center_rect"]["polygon"]

    # 1. Rent + Apartment + Inside (Should match)
    temp_db.upsert_listing(sample_listings_data["rent_apt_inside"])
    # 2. Buy + Apartment + Inside (Excluded by deal_type)
    temp_db.upsert_listing(sample_listings_data["buy_apt_inside"])
    # 3. Rent + House + Inside (Excluded by property_type)
    temp_db.upsert_listing(sample_listings_data["rent_house_inside"])
    # 4. Rent + Apartment + Outside North (Excluded by polygon)
    temp_db.upsert_listing(sample_listings_data["rent_apt_outside_north"])

    results = temp_db.search_listings(polygon=poly, deal_type="rent", property_type="apartment")
    assert len(results) == 1
    assert results[0]["id"] == sample_listings_data["rent_apt_inside"]["id"]


def test_t3_c04_price_drop_detection_during_scheduled_scan(
    temp_db: ListingDatabase,
    sample_listings_data: Dict[str, Any],
) -> None:
    """Scheduled scan detects re-scraped price drop, updates DB, and tracks price history."""
    # 1. Initial ingestion
    temp_db.upsert_listing(sample_listings_data["price_drop_initial"])
    initial_row = temp_db.get_listing("otodom:wa_drop_07")
    assert initial_row["effective_price"] == 5000.0
    assert initial_row["price_drop"] == 0.0

    # 2. Re-scraped with reduced price
    temp_db.upsert_listing(sample_listings_data["price_drop_reduced"])
    updated_row = temp_db.get_listing("otodom:wa_drop_07")
    assert updated_row["effective_price"] == 4200.0
    assert updated_row["price_drop"] == 800.0
    assert updated_row["price_drop_percent"] == 16.0


def test_t3_c05_sheets_user_sync_during_active_scheduler_scan(
    temp_db: ListingDatabase,
    mock_sheets_service: MockSheetsService,
) -> None:
    """Sheets sync thread updates user access while simulated scraper executes without DB lock collision."""
    for i in range(20):
        temp_db.set_user_status(f"sync_stress_{i}", "pending")

    def run_db_upserts():
        for j in range(20):
            temp_db.upsert_listing({"id": f"scan_{j}", "city": "Warsaw", "price_pln": 3000.0 + j})
            time.sleep(0.002)

    def run_sheets_sync():
        mock_sheets_service.sync_from_db(temp_db)
        for k in range(20):
            mock_sheets_service.simulate_admin_set_status(f"sync_stress_{k}", "active")
        mock_sheets_service.sync_to_db(temp_db)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        f1 = executor.submit(run_db_upserts)
        f2 = executor.submit(run_sheets_sync)
        f1.result()
        f2.result()

    for i in range(20):
        assert temp_db.get_user_status(f"sync_stress_{i}") == "active"


@pytest.mark.xfail(reason="Milestone 2 BotDaemon access whitelist gatekeeper pending completion", strict=False)
def test_t3_c06_banned_user_polygon_settings_update_rejected(
    temp_db: ListingDatabase,
    mock_telegram_bot: MockTelegramHarness,
) -> None:
    """Banned user attempts to send MiniApp payload updating polygon preferences; rejected."""
    cid = "banned_poly_user"
    temp_db.set_user_status(cid, "banned")
    daemon = BotDaemon(bot_client=mock_telegram_bot.client, listing_db=temp_db)

    initial_prefs = daemon.prefs_mgr.get_user_preferences(cid)
    assert initial_prefs.boundary_polygon is None

    poly = [[52.22, 21.00], [52.24, 21.00], [52.24, 21.02]]
    mock_telegram_bot.simulate_webapp_data(daemon, cid, {"boundary_polygon": poly})

    last_msg = mock_telegram_bot.last_sent_message(cid)
    assert last_msg is not None
    assert "ошибка" in last_msg["payload"]["text"].lower() or "не позволяет" in last_msg["payload"]["text"].lower() or "заблокирован" in last_msg["payload"]["text"].lower()


@pytest.mark.xfail(reason="Milestone 4 caption badges pending creation", strict=False)
def test_t3_c07_price_per_sqm_display_with_price_drop_badge(
    temp_db: ListingDatabase,
    sample_listings_data: Dict[str, Any],
) -> None:
    """Telegram card formatting for listing with both price per m² and active price reduction."""
    temp_db.upsert_listing(sample_listings_data["price_drop_initial"])
    temp_db.upsert_listing(sample_listings_data["price_drop_reduced"])
    listing_row = temp_db.get_listing("otodom:wa_drop_07")

    client = TelegramBotClient(bot_token="123456:MOCK_TOKEN", mock_mode=True)
    caption = client.build_card_caption(listing_row)

    assert "70.0 zł/m²" in caption or "70 zł/m²" in caption
    assert "🔥 Снижение цены" in caption
    assert "-800 PLN" in caption


@pytest.mark.xfail(reason="Milestone 5 MiniAppServer /health endpoint pending creation", strict=False)
def test_t3_c08_miniapp_server_health_during_heavy_concurrent_db_writes(
    test_server: TestServerHarness,
    temp_db: ListingDatabase,
) -> None:
    """Verify /health endpoint responds < 200ms while DB is executing 50 concurrent upserts."""
    def heavy_writes():
        for i in range(50):
            temp_db.upsert_listing({"id": f"heavy_{i}", "city": "Warsaw", "price_pln": 2000.0 + i})

    t_writer = threading.Thread(target=heavy_writes)
    t_writer.start()

    start_t = time.time()
    status, data = test_server.get_json("/health")
    duration = time.time() - start_t

    t_writer.join(timeout=2.0)

    assert status == 200
    assert data.get("status") == "ok"
    assert duration < 0.20


def test_t3_c09_buy_deal_type_with_price_drop_and_price_per_sqm(
    temp_db: ListingDatabase,
) -> None:
    """Buy listing (800,000 PLN, 80 m² -> 10,000 PLN/m²) drops to 750,000 PLN; verify metrics."""
    # Step 1: 800,000 PLN
    temp_db.upsert_listing({
        "id": "luxury_buy", "composite_id": "otodom:luxury_buy", "source": "otodom",
        "city": "Warsaw", "deal_type": "buy", "price_pln": 800000.0, "effective_price": 800000.0,
        "area_sqm": 80.0,
    })
    r1 = temp_db.get_listing("otodom:luxury_buy")
    assert r1["price_per_sqm"] == 10000.0
    assert r1["price_drop"] == 0.0

    # Step 2: 750,000 PLN
    temp_db.upsert_listing({
        "id": "luxury_buy", "composite_id": "otodom:luxury_buy", "source": "otodom",
        "city": "Warsaw", "deal_type": "buy", "price_pln": 750000.0, "effective_price": 750000.0,
        "area_sqm": 80.0,
    })
    r2 = temp_db.get_listing("otodom:luxury_buy")
    assert r2["price_per_sqm"] == 9375.0
    assert r2["price_drop"] == 50000.0
    assert r2["price_drop_percent"] == 6.2


def test_t3_c10_preferences_pre_filter_polygon_plus_budget_plus_deal_type(
    test_polygons: Dict[str, Any],
) -> None:
    """Verify matches_pre_filter evaluates budget, deal type, and polygon simultaneously."""
    poly_data = test_polygons["warsaw_center_rect"]
    prefs = UserPreferences(
        chat_id="pref_c10",
        city="warsaw",
        deal_type="rent",
        max_price=4000.0,
        boundary_polygon=poly_data["polygon"],
    )

    # 1. Matches all criteria (inside, rent, price 3500 <= 4000)
    match_all = {"city": "warsaw", "deal_type": "rent", "price_pln": 3500.0, "latitude": poly_data["inside_point"][0], "longitude": poly_data["inside_point"][1]}
    assert prefs.matches_pre_filter(match_all) is True

    # 2. Matches budget and deal_type, but outside polygon -> False
    out_poly = {"city": "warsaw", "deal_type": "rent", "price_pln": 3500.0, "latitude": poly_data["outside_point_north"][0], "longitude": poly_data["outside_point_north"][1]}
    assert prefs.matches_pre_filter(out_poly) is False

    # 3. Inside polygon and rent, but price exceeds budget -> False
    over_budget = {"city": "warsaw", "deal_type": "rent", "price_pln": 6000.0, "latitude": poly_data["inside_point"][0], "longitude": poly_data["inside_point"][1]}
    assert prefs.matches_pre_filter(over_budget) is False

    # 4. Inside polygon and within budget, but deal_type is buy -> False
    wrong_deal = {"city": "warsaw", "deal_type": "buy", "price_pln": 3500.0, "latitude": poly_data["inside_point"][0], "longitude": poly_data["inside_point"][1]}
    assert prefs.matches_pre_filter(wrong_deal) is False


def test_t3_c11_sheets_sync_updates_request_count_after_bot_commands(
    temp_db: ListingDatabase,
    mock_sheets_service: MockSheetsService,
) -> None:
    """User issues actions; request count increments and syncs to Google Sheets webhook."""
    cid = "user_c11"
    temp_db.set_user_status(cid, "active")
    temp_db.increment_user_request_count(cid)
    temp_db.increment_user_request_count(cid)
    temp_db.increment_user_request_count(cid)
    temp_db.increment_user_request_count(cid)

    # Sync to sheets
    mock_sheets_service.sync_from_db(temp_db)
    sheet_record = mock_sheets_service.users_tab[cid]
    assert sheet_record["request_count"] == 4


@pytest.mark.xfail(reason="Milestone 2 BotDaemon access whitelist gatekeeper pending completion", strict=False)
def test_t3_c12_scheduler_scan_skips_notifications_for_banned_users(
    temp_db: ListingDatabase,
    mock_telegram_bot: MockTelegramHarness,
) -> None:
    """Background scan identifies candidate listing; notification dispatch to banned user is suppressed."""
    daemon = BotDaemon(bot_client=mock_telegram_bot.client, listing_db=temp_db)
    banned_cid = "banned_c12"
    temp_db.set_user_status(banned_cid, "banned")

    mock_telegram_bot.reset()
    daemon.handle_check_now(banned_cid)
    sent = [m for m in mock_telegram_bot.sent_messages if str(m["payload"].get("chat_id")) == banned_cid and "найден" in m["payload"].get("text", "").lower()]
    assert len(sent) == 0, "Banned user must receive zero listing card notifications"


def test_t3_c13_house_property_type_with_polygon_and_price_history(
    temp_db: ListingDatabase,
    test_polygons: Dict[str, Any],
) -> None:
    """House listing inside polygon undergoes price drop; verify spatial query and price history."""
    poly = test_polygons["warsaw_center_rect"]["polygon"]
    in_pt = test_polygons["warsaw_center_rect"]["inside_point"]

    # Initial house at 8,000 PLN
    temp_db.upsert_listing({
        "id": "house_c13", "composite_id": "olx:house_c13", "source": "olx",
        "city": "Warsaw", "property_type": "house", "deal_type": "rent",
        "price_pln": 8000.0, "effective_price": 8000.0, "latitude": in_pt[0], "longitude": in_pt[1],
    })
    # Rescraped at 7,200 PLN (-800 PLN, -10%)
    temp_db.upsert_listing({
        "id": "house_c13", "composite_id": "olx:house_c13", "source": "olx",
        "city": "Warsaw", "property_type": "house", "deal_type": "rent",
        "price_pln": 7200.0, "effective_price": 7200.0, "latitude": in_pt[0], "longitude": in_pt[1],
    })

    results = temp_db.search_listings(polygon=poly, property_type="house")
    assert len(results) == 1
    assert results[0]["id"] == "house_c13"
    assert results[0]["price_drop"] == 800.0
    assert results[0]["previous_price"] == 8000.0


def test_t3_c14_concurrent_miniapp_settings_and_bot_search(
    temp_db: ListingDatabase,
    mock_telegram_bot: MockTelegramHarness,
) -> None:
    """User submits MiniApp polygon update while simultaneously firing /check_now."""
    cid = "user_c14"
    temp_db.set_user_status(cid, "active")
    daemon = BotDaemon(bot_client=mock_telegram_bot.client, listing_db=temp_db)

    def send_settings():
        mock_telegram_bot.simulate_webapp_data(daemon, cid, {"city": "warsaw", "deal_type": "buy"})

    def send_search():
        mock_telegram_bot.simulate_command(daemon, cid, "/check_now")

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        f1 = executor.submit(send_settings)
        f2 = executor.submit(send_search)
        f1.result()
        f2.result()

    prefs = daemon.prefs_mgr.get_user_preferences(cid)
    assert prefs.deal_type == "buy"


@pytest.mark.xfail(reason="Milestone 5 MiniAppServer /health endpoint pending creation", strict=False)
def test_t3_c15_dynamic_port_health_plus_bot_daemon_lifecycle(
    test_server: TestServerHarness,
    mock_telegram_bot: MockTelegramHarness,
) -> None:
    """Full server lifecycle: MiniAppServer running on dynamic port while BotDaemon polls in parallel."""
    daemon = BotDaemon(bot_client=mock_telegram_bot.client, poll_timeout=1)
    daemon.start(blocking=False)

    try:
        status, data = test_server.get_json("/health")
        assert status == 200
        assert data.get("status") == "ok"
        assert daemon._running is True
    finally:
        daemon.stop()
        assert daemon._running is False


def test_t3_c16_full_quad_filter_rent_apartment_polygon_price_range(
    temp_db: ListingDatabase,
    sample_listings_data: Dict[str, Any],
    test_polygons: Dict[str, Any],
) -> None:
    """End-to-end multi-parameter query: deal_type=rent, property_type=apartment, min/max price, polygon boundary."""
    poly = test_polygons["warsaw_center_rect"]["polygon"]

    # Ingest diverse listings
    temp_db.upsert_listing(sample_listings_data["rent_apt_inside"])
    temp_db.upsert_listing(sample_listings_data["buy_apt_inside"])
    temp_db.upsert_listing(sample_listings_data["rent_house_inside"])
    temp_db.upsert_listing(sample_listings_data["rent_apt_outside_north"])

    results = temp_db.search_listings(
        city="Warsaw",
        deal_type="rent",
        property_type="apartment",
        min_price=3000.0,
        max_price=4000.0,
        polygon=poly,
    )

    assert len(results) == 1
    assert results[0]["id"] == sample_listings_data["rent_apt_inside"]["id"]
    assert results[0]["effective_price"] == 3600.0
    assert results[0]["price_per_sqm"] == 80.0
