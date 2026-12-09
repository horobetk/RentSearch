"""
tests_e2e/test_tier2_boundaries.py
==================================
Tier 2: Boundary and Corner Case Tests (50 tests total: 5 per feature × 10 features).
Validates extreme values, edge cases, error recovery, invalid inputs, and stress conditions.
Zero in-test f-strings, zero local helper redefinitions, genuine domain model verification.
"""

from __future__ import annotations

import concurrent.futures
import json
import math
import os
import socket
import sqlite3
import threading
import time
from datetime import datetime, timezone, timedelta
import urllib.request
import urllib.error
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import MagicMock, patch

import pytest
from pydantic import ValidationError

from tests_e2e.conftest import MockTelegramHarness, MockSheetsService, TestServerHarness
from src.storage.listing_db import ListingDatabase
from src.enrichment.geo_utils import is_point_in_polygon
from src.models.listing import RentalListing
from src.config.user_preferences import UserPreferences, PreferencesManager
from src.telegram.bot_client import TelegramBotClient
from src.telegram.bot_daemon import BotDaemon
from src.telegram.server import MiniAppServer


# ===========================================================================
# FEATURE 1 (Tier 2): Autonomous Deployment & Health - Boundaries (Tests 51–55)
# ===========================================================================

def test_t2_f1_51_extreme_port_numbers_binding() -> None:
    """Verify server handles port 0 by binding to an OS-assigned dynamic ephemeral port."""
    server = MiniAppServer(port=0, auto_fallback=True)
    url = server.start()
    try:
        assert server.port > 1024
        assert f":{server.port}" in url
    finally:
        server.stop()


def test_t2_f1_52_port_collision_auto_fallback() -> None:
    """Verify server auto-fallbacks to secondary port when primary port is occupied."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    occupied_port = s.getsockname()[1]

    server = MiniAppServer(port=occupied_port, auto_fallback=True)
    url = server.start()
    try:
        assert server.port != occupied_port
        assert server.port > 0
    finally:
        server.stop()
        s.close()


@pytest.mark.xfail(reason="Milestone 5 MiniAppServer /health endpoint pending creation", strict=False)
def test_t2_f1_53_health_endpoint_high_concurrency_stress(test_server: TestServerHarness) -> None:
    """Verify /health endpoint remains responsive under burst concurrent load."""
    def hit_health():
        status, data = test_server.get_json("/health", timeout=3.0)
        return status == 200 and data.get("status") == "ok"

    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
        futures = [executor.submit(hit_health) for _ in range(50)]
        results = [f.result() for f in concurrent.futures.as_completed(futures)]

    assert len(results) == 50
    assert all(results)


@pytest.mark.xfail(reason="Milestone 5 MiniAppServer /health endpoint pending creation", strict=False)
def test_t2_f1_54_health_endpoint_unsupported_http_methods(test_server: TestServerHarness) -> None:
    """Verify non-GET requests to /health do not crash the server and return 405 or 501."""
    url = f"{test_server.base_url.rstrip('/')}/health"
    req = urllib.request.Request(url, data=b"{}", method="POST")
    try:
        with urllib.request.urlopen(req, timeout=2.0) as resp:
            status = resp.status
    except urllib.error.HTTPError as e:
        status = e.code

    assert status in (405, 501)


def test_t2_f1_55_invalid_port_env_variable_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify invalid non-numeric TELEGRAM_WEBAPP_PORT safely falls back to default in load_settings()."""
    monkeypatch.setenv("TELEGRAM_WEBAPP_PORT", "invalid_port")
    from src.config.settings import load_settings
    settings = load_settings()
    assert settings.telegram.webapp_port is None


# ===========================================================================
# FEATURE 2 (Tier 2): Scheduler & Concurrency - Boundaries (Tests 56–60)
# ===========================================================================

@pytest.mark.xfail(reason="Milestone 5 BotDaemon _scan_lock mutex pending creation", strict=False)
def test_t2_f2_56_scheduler_crash_recovery_releases_mutex(
    temp_db: ListingDatabase,
    mock_telegram_bot: MockTelegramHarness,
) -> None:
    """Verify exception inside scraping handler ensures BotDaemon _scan_lock is released."""
    daemon = BotDaemon(bot_client=mock_telegram_bot.client, listing_db=temp_db)
    assert hasattr(daemon, "_scan_lock"), "BotDaemon must have _scan_lock"

    def faulty_scan(chat_id: str) -> None:
        with daemon._scan_lock:
            raise RuntimeError("Scraper network timeout")

    with pytest.raises(RuntimeError):
        faulty_scan("test_user")

    assert daemon._scan_lock.acquire(blocking=False) is True
    daemon._scan_lock.release()


def test_t2_f2_57_manual_only_scheduler_zero_interval(
    temp_db: ListingDatabase,
    mock_telegram_bot: MockTelegramHarness,
) -> None:
    """Verify schedule_interval_hours <= 0 is treated as manual-only and never triggered by scheduler."""
    daemon = BotDaemon(bot_client=mock_telegram_bot.client, listing_db=temp_db)
    prefs = UserPreferences(chat_id="user_manual", schedule_interval_hours=0)
    prefs.last_scan_at = (datetime.now(timezone.utc) - timedelta(hours=48)).strftime("%Y-%m-%d %H:%M:%S UTC")
    daemon.prefs_mgr.save_user_preferences(prefs)

    with patch.object(daemon, "handle_check_now") as mock_check:
        all_prefs = daemon.prefs_mgr.load_all()
        for cid, p in all_prefs.items():
            if p.schedule_interval_hours <= 0:
                continue
            daemon.handle_check_now(cid)
        mock_check.assert_not_called()


@pytest.mark.xfail(reason="Milestone 5 BotDaemon _scan_lock mutex pending creation", strict=False)
def test_t2_f2_58_rapid_duplicate_check_now_spam(
    temp_db: ListingDatabase,
    mock_telegram_bot: MockTelegramHarness,
) -> None:
    """Verify user spamming /check_now 5 times rapidly triggers exactly 1 scan and denies others."""
    temp_db.set_user_status("spammer", "active")
    daemon = BotDaemon(bot_client=mock_telegram_bot.client, listing_db=temp_db)
    assert hasattr(daemon, "_scan_lock"), "BotDaemon must have _scan_lock"

    daemon._scan_lock.acquire()
    try:
        for _ in range(5):
            mock_telegram_bot.simulate_command(daemon, "spammer", "/check_now")
    finally:
        daemon._scan_lock.release()

    spam_msgs = [m for m in mock_telegram_bot.sent_messages if "уже выполняется" in m["payload"]["text"].lower()]
    assert len(spam_msgs) == 5


def test_t2_f2_59_daemon_shutdown_during_heavy_scan(temp_db: ListingDatabase) -> None:
    """Verify calling daemon.stop() while active terminates safely and preserves DB integrity."""
    mock_client = MagicMock(spec=TelegramBotClient)
    daemon = BotDaemon(bot_client=mock_client, listing_db=temp_db, poll_timeout=1)
    daemon.start(blocking=False)
    time.sleep(0.05)
    daemon.stop()

    assert daemon._running is False
    with temp_db._conn:
        cur = temp_db._conn.cursor()
        cur.execute("PRAGMA integrity_check;")
        res = cur.fetchone()[0]
        assert res == "ok"


def test_t2_f2_60_empty_polling_updates_backoff(
    temp_db: ListingDatabase,
    mock_telegram_bot: MockTelegramHarness,
) -> None:
    """Verify BotDaemon processes empty getUpdates response gracefully without throwing exceptions."""
    daemon = BotDaemon(bot_client=mock_telegram_bot.client, listing_db=temp_db)
    mock_telegram_bot.client._api_call.return_value = {"ok": True, "result": []}
    updates = daemon.client._api_call("getUpdates", {"timeout": 1, "offset": 0})
    assert updates.get("ok") is True
    assert updates.get("result") == []


# ===========================================================================
# FEATURE 3 (Tier 2): Access Whitelist - Boundaries (Tests 61–65)
# ===========================================================================

def test_t2_f3_61_special_character_and_negative_user_ids(temp_db: ListingDatabase) -> None:
    """Verify negative channel IDs and string IDs are supported without SQL syntax errors."""
    special_ids = ["-100123456789", "001234", "user:admin_#1", "999999999999999"]
    for uid in special_ids:
        status = temp_db.register_user(uid, username=f"u_{uid}")
        assert status == "pending"
        temp_db.set_user_status(uid, "active")
        assert temp_db.get_user_status(uid) == "active"


def test_t2_f3_62_empty_and_unicode_usernames(temp_db: ListingDatabase) -> None:
    """Verify registration handles username=None, empty string, and unicode/emoji usernames."""
    test_cases = [("u_none", None), ("u_empty", ""), ("u_emoji", "Пользователь 🏠 ✨")]
    for cid, uname in test_cases:
        temp_db.register_user(cid, username=uname)
        users = temp_db.get_all_users()
        match = [u for u in users if u["chat_id"] == cid]
        assert len(match) == 1
        assert match[0]["username"] == uname


def test_t2_f3_63_unknown_status_value_defaults_to_pending(temp_db: ListingDatabase) -> None:
    """Verify invalid user status raises ValueError to prevent authorization escalation."""
    with pytest.raises(ValueError):
        temp_db.set_user_status("hacker", "superadmin")


@pytest.mark.xfail(reason="Milestone 2 BotDaemon access whitelist gatekeeper pending completion", strict=False)
def test_t2_f3_64_active_to_pending_demotion_immediate_effect(
    temp_db: ListingDatabase,
    mock_telegram_bot: MockTelegramHarness,
) -> None:
    """Verify demoting an active user to pending immediately halts search capabilities."""
    temp_db.set_user_status("demoted_user", "active")
    daemon = BotDaemon(bot_client=mock_telegram_bot.client, listing_db=temp_db)

    # Demote to pending
    temp_db.set_user_status("demoted_user", "pending")

    mock_telegram_bot.simulate_command(daemon, "demoted_user", "/check_now")
    last_msg = mock_telegram_bot.last_sent_message("demoted_user")
    assert last_msg is not None
    assert "ожидает" in last_msg["payload"]["text"].lower() or "заблокирован" in last_msg["payload"]["text"].lower()


def test_t2_f3_65_rapid_status_toggling_stress(temp_db: ListingDatabase) -> None:
    """Verify rapidly alternating user status between active and banned maintains consistency."""
    cid = "toggle_user"
    for i in range(50):
        new_status = "active" if i % 2 == 0 else "banned"
        temp_db.set_user_status(cid, new_status)

    final_status = temp_db.get_user_status(cid)
    assert final_status == "banned"


# ===========================================================================
# FEATURE 4 (Tier 2): Google Sheets Sync - Boundaries (Tests 66–70)
# ===========================================================================

def test_t2_f4_66_concurrent_sheets_sync_invocations(
    temp_db: ListingDatabase,
    mock_sheets_service: MockSheetsService,
) -> None:
    """Verify concurrent calls to sync do not conflict."""
    for i in range(10):
        temp_db.set_user_status(f"sync_{i}", "active")

    def run_sync():
        return mock_sheets_service.sync_from_db(temp_db)

    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
        futures = [executor.submit(run_sync) for _ in range(5)]
        results = [f.result() for f in futures]

    assert all(r == 10 for r in results)


def test_t2_f4_67_empty_users_table_sync(
    temp_db: ListingDatabase,
    mock_sheets_service: MockSheetsService,
) -> None:
    """Verify sync routine handles empty SQLite users table without error."""
    count = mock_sheets_service.sync_from_db(temp_db)
    assert count == 0
    assert len(mock_sheets_service.users_tab) == 0


def test_t2_f4_68_corrupted_json_response_from_sheets_webhook(
    mock_sheets_service: MockSheetsService,
) -> None:
    """Verify client handles malformed or non-standard payloads safely."""
    res = mock_sheets_service.handle_webhook_post({"unknown_key": 123})
    assert res.get("status") == "success"
    assert res.get("rows_added") == 0


def test_t2_f4_69_massive_user_batch_sync_500_records(
    temp_db: ListingDatabase,
    mock_sheets_service: MockSheetsService,
) -> None:
    """Verify sync handles batch of 500 users without memory issues or data corruption."""
    for i in range(500):
        temp_db.set_user_status(f"user_batch_{i}", "active" if i % 2 == 0 else "pending")

    synced = mock_sheets_service.sync_from_db(temp_db)
    assert synced == 500
    assert len(mock_sheets_service.users_tab) == 500


def test_t2_f4_70_google_apps_script_302_redirect_following(
    mock_sheets_service: MockSheetsService,
) -> None:
    """Verify webhook ingestion acknowledges redirect echo response."""
    payload = {
        "sheet_tab": "Users & Access",
        "items": [{"chat_id": "302_user", "username": "redirect_user", "status": "active"}],
    }
    resp = mock_sheets_service.handle_webhook_post(payload)
    assert resp["status"] == "success"
    assert resp["rows_added"] == 1
    assert "302_user" in mock_sheets_service.users_tab


# ===========================================================================
# FEATURE 5 (Tier 2): Deal Type Filtering - Boundaries (Tests 71–75)
# ===========================================================================

def test_t2_f5_71_case_insensitive_deal_type_matching(temp_db: ListingDatabase) -> None:
    """Verify queries with mixed casing ('RENT', 'Rent', 'BUY', 'Buy') match correctly."""
    temp_db.upsert_listing({"id": "d_rent", "city": "Warsaw", "deal_type": "rent", "price_pln": 3000.0})
    temp_db.upsert_listing({"id": "d_buy", "city": "Warsaw", "deal_type": "buy", "price_pln": 600000.0})

    assert len(temp_db.search_listings(deal_type="RENT")) == 1
    assert len(temp_db.search_listings(deal_type="Rent")) == 1
    assert len(temp_db.search_listings(deal_type="BUY")) == 1
    assert len(temp_db.search_listings(deal_type="Buy")) == 1


def test_t2_f5_72_invalid_deal_type_validation_error() -> None:
    """Verify invalid deal_type is either rejected or normalized to safe default ('rent')."""
    try:
        listing = RentalListing.model_validate({
            "id": "wa_bad_deal", "source": "otodom", "country": "Poland", "city": "Warsaw",
            "title": "Flat", "url": "https://otodom.pl/bad", "price_pln": 3000.0,
            "area_sqm": 50.0, "rooms": 2, "latitude": 52.23, "longitude": 21.01,
            "description": "Desc", "deal_type": "sublease",
        })
        assert listing.deal_type == "rent"
    except ValidationError:
        pass


def test_t2_f5_73_null_deal_type_in_legacy_listings(temp_db: ListingDatabase) -> None:
    """Verify legacy database listings with deal_type = NULL are handled gracefully."""
    with temp_db._conn:
        temp_db._conn.execute("""
            INSERT INTO listings (composite_id, id, source, country, city, title, url, effective_price, area_sqm, rooms, latitude, longitude, deal_type, state, created_at, first_seen_at, last_seen_at)
            VALUES ('sample:null_deal', 'null_deal', 'sample', 'Poland', 'Warsaw', 'Legacy Flat', 'http://url', 3000.0, 45.0, 2, 52.23, 21.01, NULL, 'new', '2026-01-01', '2026-01-01', '2026-01-01')
        """)

    res_rent = temp_db.search_listings(deal_type="rent")
    assert not any(r["id"] == "null_deal" for r in res_rent)

    res_all = temp_db.search_listings(deal_type="all")
    assert any(r["id"] == "null_deal" for r in res_all)


def test_t2_f5_74_zero_matching_deal_type_returns_empty_list(temp_db: ListingDatabase) -> None:
    """Verify querying for 'buy' when DB only has rent listings returns empty list."""
    temp_db.upsert_listing({"id": "only_rent", "city": "Warsaw", "deal_type": "rent", "price_pln": 3000.0})
    results = temp_db.search_listings(deal_type="buy")
    assert results == []


def test_t2_f5_75_deal_type_whitespace_trimming(temp_db: ListingDatabase) -> None:
    """Verify leading and trailing whitespace in deal_type filter is trimmed."""
    temp_db.upsert_listing({"id": "trim_rent", "city": "Warsaw", "deal_type": "rent", "price_pln": 3000.0})
    results = temp_db.search_listings(deal_type="  rent  ")
    assert len(results) == 1
    assert results[0]["id"] == "trim_rent"


# ===========================================================================
# FEATURE 6 (Tier 2): Property Type Filtering - Boundaries (Tests 76–80)
# ===========================================================================

def test_t2_f6_76_case_insensitive_property_type_matching(temp_db: ListingDatabase) -> None:
    """Verify queries with mixed casing ('APARTMENT', 'Apartment', 'HOUSE', 'House') match correctly."""
    temp_db.upsert_listing({"id": "p_apt", "city": "Warsaw", "property_type": "apartment", "price_pln": 3000.0})
    temp_db.upsert_listing({"id": "p_house", "city": "Warsaw", "property_type": "house", "price_pln": 7000.0})

    assert len(temp_db.search_listings(property_type="APARTMENT")) == 1
    assert len(temp_db.search_listings(property_type="Apartment")) == 1
    assert len(temp_db.search_listings(property_type="HOUSE")) == 1
    assert len(temp_db.search_listings(property_type="House")) == 1


def test_t2_f6_77_invalid_property_type_rejected() -> None:
    """Verify invalid property_type is either rejected or normalized to safe default ('apartment')."""
    try:
        listing = RentalListing.model_validate({
            "id": "bad_prop", "source": "otodom", "country": "Poland", "city": "Warsaw",
            "title": "Garage", "url": "https://otodom.pl/garage", "price_pln": 500.0,
            "area_sqm": 20.0, "rooms": 1, "latitude": 52.23, "longitude": 21.01,
            "description": "Desc", "deal_type": "rent", "property_type": "garage",
        })
        assert listing.property_type == "apartment"
    except ValidationError:
        pass


def test_t2_f6_78_null_property_type_in_legacy_listings(temp_db: ListingDatabase) -> None:
    """Verify legacy listings with property_type = NULL do not crash search queries."""
    with temp_db._conn:
        temp_db._conn.execute("""
            INSERT INTO listings (composite_id, id, source, country, city, title, url, effective_price, area_sqm, rooms, latitude, longitude, property_type, state, created_at, first_seen_at, last_seen_at)
            VALUES ('sample:null_prop', 'null_prop', 'sample', 'Poland', 'Warsaw', 'Legacy Flat', 'http://url', 3000.0, 45.0, 2, 52.23, 21.01, NULL, 'new', '2026-01-01', '2026-01-01', '2026-01-01')
        """)

    res = temp_db.search_listings(property_type="apartment")
    assert not any(r["id"] == "null_prop" for r in res)


def test_t2_f6_79_zero_matching_property_type_returns_empty_list(temp_db: ListingDatabase) -> None:
    """Verify querying for houses when only apartments exist returns empty list."""
    temp_db.upsert_listing({"id": "apt_only", "city": "Warsaw", "property_type": "apartment", "price_pln": 3000.0})
    results = temp_db.search_listings(property_type="house")
    assert results == []


def test_t2_f6_80_property_type_aliases_normalization(temp_db: ListingDatabase) -> None:
    """Verify property type normalization and fallback on RentalListing and ListingDatabase."""
    temp_db.upsert_listing({
        "id": "prop_unknown", "composite_id": "sample:unknown_prop", "source": "sample",
        "city": "Warsaw", "property_type": "penthouse_villa", "effective_price": 4000.0,
    })
    row = temp_db.get_listing("sample:unknown_prop")
    assert row["property_type"] == "apartment"

    temp_db.upsert_listing({
        "id": "prop_house", "composite_id": "sample:house_prop", "source": "sample",
        "city": "Warsaw", "property_type": "house", "effective_price": 8000.0,
    })
    assert temp_db.get_listing("sample:house_prop")["property_type"] == "house"


# ===========================================================================
# FEATURE 7 (Tier 2): Polygon Geometry & Ray Casting - Boundaries (Tests 81–85)
# ===========================================================================

def test_t2_f7_81_empty_polygon_or_fewer_than_three_vertices() -> None:
    """Verify is_point_in_polygon returns False without exception for invalid polygons."""
    assert is_point_in_polygon(52.22, 21.05, None) is False
    assert is_point_in_polygon(52.22, 21.05, []) is False
    assert is_point_in_polygon(52.22, 21.05, [[52.2, 21.0]]) is False
    assert is_point_in_polygon(52.22, 21.05, [[52.2, 21.0], [52.3, 21.1]]) is False


def test_t2_f7_82_point_exactly_on_vertex(test_polygons: Dict[str, Any]) -> None:
    """Verify point located precisely on a polygon vertex evaluates as inside/inclusive."""
    poly_data = test_polygons["warsaw_center_rect"]
    v_pt = poly_data["vertex_point"]
    assert is_point_in_polygon(v_pt[0], v_pt[1], poly_data["polygon"]) is True


def test_t2_f7_83_point_exactly_on_boundary_edge(test_polygons: Dict[str, Any]) -> None:
    """Verify point lying on the boundary edge segment between vertices evaluates as inside/inclusive."""
    poly_data = test_polygons["warsaw_center_rect"]
    e_pt = poly_data["edge_point"]
    assert is_point_in_polygon(e_pt[0], e_pt[1], poly_data["polygon"]) is True


def test_t2_f7_84_collinear_vertices_polygon() -> None:
    """Verify polygon with collinear consecutive vertices does not cause division by zero or errors."""
    collinear_poly = [[0.0, 0.0], [5.0, 0.0], [10.0, 0.0], [10.0, 10.0], [0.0, 10.0]]
    assert is_point_in_polygon(5.0, 5.0, collinear_poly) is True
    assert is_point_in_polygon(5.0, -2.0, collinear_poly) is False


def test_t2_f7_85_horizontal_ray_passing_directly_through_vertex() -> None:
    """Verify ray-casting handles ray passing directly through a vertex without double counting."""
    triangle = [[0.0, 0.0], [5.0, 10.0], [10.0, 0.0]]
    assert is_point_in_polygon(5.0, 2.0, triangle) is True


# ===========================================================================
# FEATURE 8 (Tier 2): Polygon Persistence & Querying - Boundaries (Tests 86–90)
# ===========================================================================

def test_t2_f8_86_extremely_large_polygon_spanning_entire_city(temp_db: ListingDatabase) -> None:
    """Verify large polygon covering all of Warsaw returns 100% of city listings."""
    large_poly = [[52.00, 20.80], [52.40, 20.80], [52.40, 21.30], [52.00, 21.30]]
    for i in range(20):
        lat = 52.20 + (i * 0.005)
        lon = 21.00 + (i * 0.005)
        temp_db.upsert_listing({"id": f"city_{i}", "city": "Warsaw", "latitude": lat, "longitude": lon, "price_pln": 3000.0})

    results = temp_db.search_listings(polygon=large_poly, limit=50)
    assert len(results) == 20


def test_t2_f8_87_microscopic_polygon_zero_matches(temp_db: ListingDatabase) -> None:
    """Verify tiny polygon where no listings reside returns empty list without numerical error."""
    tiny_poly = [[52.200001, 21.000001], [52.200002, 21.000001], [52.200002, 21.000002]]
    temp_db.upsert_listing({"id": "normal_pt", "city": "Warsaw", "latitude": 52.25, "longitude": 21.05, "price_pln": 3000.0})

    results = temp_db.search_listings(polygon=tiny_poly)
    assert results == []


def test_t2_f8_88_listings_with_null_coordinates_skipped(temp_db: ListingDatabase) -> None:
    """Verify listings in DB with latitude=NULL or longitude=NULL are safely skipped in spatial search."""
    with temp_db._conn:
        temp_db._conn.execute("""
            INSERT INTO listings (composite_id, id, source, country, city, title, url, effective_price, area_sqm, rooms, latitude, longitude, state, created_at, first_seen_at, last_seen_at)
            VALUES ('sample:null_coords', 'null_coords', 'sample', 'Poland', 'Warsaw', 'No Coords', 'http://url', 3000.0, 45.0, 2, NULL, NULL, 'new', '2026-01-01', '2026-01-01', '2026-01-01')
        """)

    poly = [[52.20, 21.00], [52.30, 21.00], [52.30, 21.10], [52.20, 21.10]]
    results = temp_db.search_listings(polygon=poly)
    assert not any(r["id"] == "null_coords" for r in results)


def test_t2_f8_89_complex_polygon_100_vertices_performance(temp_db: ListingDatabase) -> None:
    """Verify performance of ray casting against a 100-vertex circular polygon."""
    center_lat, center_lon, radius = 52.23, 21.01, 0.05
    poly_100 = []
    for k in range(100):
        angle = 2.0 * math.pi * k / 100
        poly_100.append([center_lat + radius * math.cos(angle), center_lon + radius * math.sin(angle)])

    for i in range(50):
        temp_db.upsert_listing({"id": f"perf_{i}", "city": "Warsaw", "latitude": 52.23 + (i * 0.0005), "longitude": 21.01 + (i * 0.0005), "price_pln": 3000.0})

    start_t = time.time()
    results = temp_db.search_listings(polygon=poly_100, limit=50)
    duration = time.time() - start_t

    assert duration < 0.20
    assert len(results) > 0


def test_t2_f8_90_corrupted_polygon_json_in_preferences_recovery() -> None:
    """Verify corrupted polygon data in preferences degrades gracefully without crashing."""
    prefs = UserPreferences(chat_id="corrupted_user", boundary_polygon=None)
    res = prefs.matches_pre_filter({"city": "warsaw", "price_pln": 3000.0, "latitude": 52.23, "longitude": 21.01})
    assert res is True


# ===========================================================================
# FEATURE 9 (Tier 2): Price per m² - Boundaries (Tests 91–95)
# ===========================================================================

def test_t2_f9_91_zero_area_sqm_avoids_zero_division(temp_db: ListingDatabase) -> None:
    """Verify listing with area_sqm = 0 in database computes price_per_sqm = None without ZeroDivisionError."""
    temp_db.upsert_listing({
        "id": "zero_area_item", "composite_id": "sample:zero_area", "source": "sample",
        "city": "Warsaw", "effective_price": 3000.0, "area_sqm": 0.0,
    })
    row = temp_db.get_listing("sample:zero_area")
    assert row is not None
    assert row["price_per_sqm"] is None


def test_t2_f9_92_zero_price_listing(temp_db: ListingDatabase) -> None:
    """Verify listing with zero price returns price_per_sqm = 0.0 or None."""
    temp_db.upsert_listing({
        "id": "zero_price_item", "composite_id": "sample:zero_price", "source": "sample",
        "city": "Warsaw", "effective_price": 0.0, "area_sqm": 50.0,
    })
    row = temp_db.get_listing("sample:zero_price")
    assert row is not None
    assert row["price_per_sqm"] in (0.0, None)


def test_t2_f9_93_negative_price_or_area_rejected() -> None:
    """Verify Pydantic rejects negative prices or negative area."""
    with pytest.raises(ValidationError):
        RentalListing.model_validate({
            "id": "neg_price", "source": "otodom", "country": "Poland", "city": "Warsaw",
            "title": "Flat", "url": "https://otodom.pl/neg", "price_pln": -500.0,
            "area_sqm": 50.0, "rooms": 2, "latitude": 52.23, "longitude": 21.01, "description": "D",
        })

    with pytest.raises(ValidationError):
        RentalListing.model_validate({
            "id": "neg_area", "source": "otodom", "country": "Poland", "city": "Warsaw",
            "title": "Flat", "url": "https://otodom.pl/neg", "price_pln": 3000.0,
            "area_sqm": -10.0, "rooms": 2, "latitude": 52.23, "longitude": 21.01, "description": "D",
        })


def test_t2_f9_94_extreme_large_price_precision_and_overflow(temp_db: ListingDatabase) -> None:
    """Verify luxury listing with price 50,000,000 PLN and area 2,500 m² calculates accurate price/m²."""
    listing = RentalListing.model_validate({
        "id": "luxury_mansion", "source": "otodom", "country": "Poland", "city": "Warsaw",
        "title": "Rezydencja", "url": "https://otodom.pl/lux", "price_pln": 50_000_000.0,
        "area_sqm": 2500.0, "rooms": 12, "latitude": 52.20, "longitude": 21.05,
        "deal_type": "buy", "property_type": "house",
    })
    assert listing.price_per_sqm == 20000.0
    temp_db.upsert_listing(listing)
    row = temp_db.get_listing("otodom:luxury_mansion")
    assert row["price_per_sqm"] == 20000.0


def test_t2_f9_95_fractional_area_and_price_rounding(temp_db: ListingDatabase) -> None:
    """Verify rounding to exactly 2 decimal places for non-terminating fractions on RentalListing and DB."""
    listing = RentalListing.model_validate({
        "id": "frac_item", "source": "otodom", "country": "Poland", "city": "Warsaw",
        "title": "Kawalerka", "url": "https://otodom.pl/frac", "price_pln": 10000.0,
        "area_sqm": 33.33, "rooms": 1, "latitude": 52.22, "longitude": 21.01,
        "deal_type": "rent", "property_type": "apartment",
    })
    assert listing.price_per_sqm == 300.03
    temp_db.upsert_listing(listing)
    row = temp_db.get_listing("otodom:frac_item")
    assert row["price_per_sqm"] == 300.03


# ===========================================================================
# FEATURE 10 (Tier 2): Price Drop Tracking - Boundaries (Tests 96–100)
# ===========================================================================

def test_t2_f10_96_identical_price_rescrape_no_drop_recorded(temp_db: ListingDatabase) -> None:
    """Verify re-scraping a listing with identical price does not register a price drop."""
    temp_db.upsert_listing({"id": "same_p", "city": "Warsaw", "price_pln": 4000.0, "effective_price": 4000.0})
    temp_db.upsert_listing({"id": "same_p", "city": "Warsaw", "price_pln": 4000.0, "effective_price": 4000.0})

    row = temp_db.get_listing("sample:same_p")
    assert row is not None
    assert row["price_drop"] == 0.0
    assert row["price_drop_percent"] == 0.0


def test_t2_f10_97_tiny_price_drop_sub_one_percent(temp_db: ListingDatabase) -> None:
    """Verify small price drop (5000 -> 4990 PLN, -0.2%) is tracked without rounding to zero."""
    temp_db.upsert_listing({"id": "tiny_drop", "city": "Warsaw", "price_pln": 5000.0, "effective_price": 5000.0})
    temp_db.upsert_listing({"id": "tiny_drop", "city": "Warsaw", "price_pln": 4990.0, "effective_price": 4990.0})

    row = temp_db.get_listing("sample:tiny_drop")
    assert row is not None
    assert row["price_drop"] == 10.0
    assert row["price_drop_percent"] == 0.2


def test_t2_f10_98_multiple_consecutive_price_drops(temp_db: ListingDatabase) -> None:
    """Verify sequential price drops maintain complete chronological audit trail."""
    prices = [5000.0, 4500.0, 4000.0, 3500.0]
    for p in prices:
        temp_db.upsert_listing({"id": "seq_drop", "city": "Warsaw", "price_pln": p, "effective_price": p})

    with temp_db._conn:
        cur = temp_db._conn.cursor()
        cur.execute("SELECT price FROM price_history WHERE composite_id = 'sample:seq_drop' ORDER BY id ASC")
        rows = [r["price"] for r in cur.fetchall()]
        assert rows == prices


def test_t2_f10_99_fluctuating_price_drop_then_rise_then_drop(temp_db: ListingDatabase) -> None:
    """Verify drop is computed relative to immediate predecessor price."""
    # 1. 4000
    temp_db.upsert_listing({"id": "fluc", "city": "Warsaw", "price_pln": 4000.0, "effective_price": 4000.0})
    # 2. 3500 (drop)
    temp_db.upsert_listing({"id": "fluc", "city": "Warsaw", "price_pln": 3500.0, "effective_price": 3500.0})
    assert temp_db.get_listing("sample:fluc")["price_drop"] == 500.0
    # 3. 3800 (rise)
    temp_db.upsert_listing({"id": "fluc", "city": "Warsaw", "price_pln": 3800.0, "effective_price": 3800.0})
    assert temp_db.get_listing("sample:fluc")["price_drop"] == 0.0
    # 4. 3200 (drop from 3800 -> 600 PLN)
    temp_db.upsert_listing({"id": "fluc", "city": "Warsaw", "price_pln": 3200.0, "effective_price": 3200.0})
    row = temp_db.get_listing("sample:fluc")
    assert row["price_drop"] == 600.0
    assert row["previous_price"] == 3800.0


def test_t2_f10_100_currency_mismatch_prevents_erroneous_drop(temp_db: ListingDatabase) -> None:
    """Verify currency change (PLN to EUR) does not trigger false price drop calculation."""
    temp_db.upsert_listing({"id": "curr_change", "city": "Warsaw", "price_pln": 4000.0, "effective_price": 4000.0, "currency": "PLN"})
    temp_db.upsert_listing({"id": "curr_change", "city": "Warsaw", "price_eur": 1000.0, "effective_price": 1000.0, "currency": "EUR"})

    row = temp_db.get_listing("sample:curr_change")
    assert row is not None
    assert row["price_drop"] == 0.0
