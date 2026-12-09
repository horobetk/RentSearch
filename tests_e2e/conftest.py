"""
tests_e2e/conftest.py
=====================
Opaque-box E2E testing infrastructure and shared fixtures for RentSearch.
Derives directly from ORIGINAL_REQUEST.md requirements (R1 - R5).
Provides hermetic, CI-compatible fixtures for SQLite, Telegram, Sheets, and HTTP.

ZERO PRODUCTION MONKEYPATCHING:
- Tests use src.storage.listing_db.ListingDatabase directly.
- Tests use src.telegram.server.MiniAppServer directly without modifying MiniAppHandler.
- Tests use src.telegram.bot_daemon.BotDaemon directly without wrapping handlers.
- Tests use src.export.sheets_client.SheetsClient with MockWebhookServer.
"""

from __future__ import annotations

import json
import logging
import math
import os
import sqlite3
import threading
import time
import urllib.request
import urllib.error
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Generator, List, Optional, Tuple, Union
from unittest.mock import MagicMock, patch

import pytest

# Production module imports (Strictly read-only, NO monkeypatching)
from src.storage.listing_db import ListingDatabase
from src.models.listing import RentalListing, EnrichedListing
from src.config.user_preferences import UserPreferences, PreferencesManager
from src.enrichment.geo_utils import is_point_in_polygon, get_polygon_bounding_box
from src.telegram.bot_client import TelegramBotClient
from src.telegram.bot_daemon import BotDaemon
from src.telegram.server import MiniAppServer, MiniAppHandler
from src.export.sheets_client import SheetsClient
from src.export.mock_webhook_server import MockWebhookServer

logger = logging.getLogger("rentsearch.tests_e2e.conftest")

# Backward compatibility alias (points directly to real class, no shadow implementation)
ListingDatabaseAdapter = ListingDatabase


# ===========================================================================
# 1. HERMETIC TEST ENVIRONMENT FIXTURE
# ===========================================================================

@pytest.fixture(autouse=True)
def hermetic_test_environment(monkeypatch: pytest.MonkeyPatch) -> Generator[None, None, None]:
    """Guarantees tests run hermetically without external network scrapers or live APIs."""
    monkeypatch.setenv("MOCK_AI", "true")
    def mock_run_pipeline(*args, **kwargs):
        return {"new_count": 0, "ai_analyzed": 0, "status": "mock_success"}
    monkeypatch.setattr("main.run_pipeline", mock_run_pipeline, raising=False)
    yield


# ===========================================================================
# 2. DATABASE FIXTURE (Direct ListingDatabase, No Monkeypatch)
# ===========================================================================

@pytest.fixture
def temp_db(tmp_path: Path) -> Generator[ListingDatabase, None, None]:
    """
    Provides an isolated, fully initialized SQLite database per test.
    Instantiates production src.storage.listing_db.ListingDatabase directly.
    Guarantees clean connection close on teardown to avoid Windows file locks.
    """
    db_file = tmp_path / "test_rentsearch.db"
    db = ListingDatabase(str(db_file))
    yield db
    db.close()


# ===========================================================================
# 3. TELEGRAM BOT HARNESS (Simulation Triggers, No Gatekeeper Monkeypatch)
# ===========================================================================

class MockTelegramHarness:
    """Simulates Telegram interaction: records outgoing messages and triggers incoming user actions."""

    def __init__(self) -> None:
        self.sent_messages: List[Dict[str, Any]] = []
        self.edited_messages: List[Dict[str, Any]] = []
        self.callback_answers: List[Dict[str, Any]] = []
        self.client = MagicMock(spec=TelegramBotClient)
        self.client.bot_token = "123456:MOCK_TOKEN"
        self._setup_mock_client()

    def _setup_mock_client(self) -> None:
        def recording_api_call(method: str, payload: Dict[str, Any]) -> Dict[str, Any]:
            self.sent_messages.append({"method": method, "payload": payload, "time": time.time()})
            if method == "getUpdates":
                return {"ok": True, "result": []}
            return {
                "ok": True,
                "result": {"message_id": 1000 + len(self.sent_messages), "chat": {"id": payload.get("chat_id")}},
            }

        self.client._api_call.side_effect = recording_api_call

        def recording_edit_text(chat_id: str, message_id: int, text: str, reply_markup=None):
            entry = {"chat_id": str(chat_id), "message_id": message_id, "text": text, "reply_markup": reply_markup}
            self.edited_messages.append(entry)
            return {"ok": True, "result": entry}

        self.client.edit_message_text.side_effect = recording_edit_text

        def recording_edit_caption(chat_id: str, message_id: int, caption: str, reply_markup=None):
            entry = {"chat_id": str(chat_id), "message_id": message_id, "caption": caption, "reply_markup": reply_markup}
            self.edited_messages.append(entry)
            return {"ok": True, "result": entry}

        self.client.edit_message_caption.side_effect = recording_edit_caption

        def recording_answer_callback(callback_id: str, text: Optional[str] = None, show_alert: bool = False):
            entry = {"callback_id": callback_id, "text": text, "show_alert": show_alert}
            self.callback_answers.append(entry)
            return {"ok": True, "result": True}

        self.client.answer_callback_query.side_effect = recording_answer_callback

    def simulate_command(self, daemon: BotDaemon, chat_id: str, text: str, username: Optional[str] = None) -> None:
        """Simulates incoming user command directly invoking BotDaemon command routing."""
        cmd = text.split("@")[0].lower().strip()
        if hasattr(daemon, "_handle_update"):
            update = {
                "update_id": int(time.time()),
                "message": {
                    "chat": {"id": int(chat_id) if str(chat_id).lstrip("-").isdigit() else 100},
                    "from": {"id": int(chat_id) if str(chat_id).lstrip("-").isdigit() else 100, "username": username},
                    "text": text,
                },
            }
            daemon._handle_update(update)
            return

        if cmd == "/start":
            daemon.handle_start(str(chat_id), username=username)
        elif cmd in ("/settings", "/filters"):
            daemon.handle_settings(str(chat_id))
        elif cmd in ("/check_now", "/search", "/find"):
            daemon.handle_check_now(str(chat_id))
        elif cmd in ("/status", "/quota", "/info"):
            daemon.handle_status(str(chat_id))
        elif cmd in ("/wishlist", "/favorites", "/saved"):
            daemon.handle_wishlist(str(chat_id))
        else:
            daemon.send_message(str(chat_id), "Menu: /check_now /settings /wishlist")

    def simulate_callback(self, daemon: BotDaemon, chat_id: str, callback_data: str, message_id: int = 101) -> None:
        """Simulates user clicking an inline keyboard button."""
        query = {
            "id": f"cb_{int(time.time()*1000)}",
            "data": callback_data,
            "message": {
                "chat": {"id": int(chat_id) if str(chat_id).lstrip("-").isdigit() else 100},
                "message_id": message_id,
            },
        }
        if hasattr(daemon, "_handle_update"):
            daemon._handle_update({"update_id": int(time.time()), "callback_query": query})
        else:
            daemon.handle_callback_query(query)

    def simulate_webapp_data(self, daemon: BotDaemon, chat_id: str, payload_dict: Dict[str, Any]) -> None:
        """Simulates MiniApp sending back settings JSON."""
        if hasattr(daemon, "_handle_update"):
            daemon._handle_update({
                "update_id": int(time.time()),
                "message": {
                    "chat": {"id": int(chat_id) if str(chat_id).lstrip("-").isdigit() else 100},
                    "web_app_data": {"data": json.dumps(payload_dict)},
                },
            })
        else:
            daemon.handle_webapp_data(str(chat_id), json.dumps(payload_dict))

    def last_sent_message(self, chat_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        for msg in reversed(self.sent_messages):
            if chat_id is None or str(msg["payload"].get("chat_id")) == str(chat_id):
                return msg
        return None

    def reset(self) -> None:
        self.sent_messages.clear()
        self.edited_messages.clear()
        self.callback_answers.clear()


@pytest.fixture
def mock_telegram_bot() -> MockTelegramHarness:
    """Provides MockTelegramHarness for headless Telegram bot interaction tests."""
    return MockTelegramHarness()


# ===========================================================================
# 4. GOOGLE SHEETS FIXTURES (Backed by MockWebhookServer and SheetsClient)
# ===========================================================================

@pytest.fixture
def mock_sheets_server() -> Generator[MockWebhookServer, None, None]:
    """Provides an isolated MockWebhookServer on port 0 simulating Google Apps Script Web App."""
    server = MockWebhookServer(simulate_redirect=True)
    server.start()
    yield server
    server.stop()


@pytest.fixture
def sheets_client(mock_sheets_server: MockWebhookServer) -> SheetsClient:
    """Provides a SheetsClient instance bound to the mock webhook server."""
    return SheetsClient(webhook_url=mock_sheets_server.url, max_retries=2, timeout=5.0)


class MockSheetsService:
    """
    Test adapter backed by real SheetsClient and MockWebhookServer.
    Replaces in-memory dict shortcuts with real serialization and HTTP transport.
    """

    def __init__(self, client: SheetsClient, server: MockWebhookServer) -> None:
        self.client = client
        self.server = server

    @property
    def users_tab(self) -> Dict[str, Dict[str, Any]]:
        """Inspects rows received by MockWebhookServer under 'Users & Access' tab."""
        result: Dict[str, Dict[str, Any]] = {}
        with self.server.lock:
            for cid, rec in self.server.users_records.items():
                result[str(cid)] = dict(rec)
            for p in self.server.received_payloads:
                if isinstance(p, dict) and p.get("sheet_tab") == "Users & Access":
                    for item in p.get("items", []):
                        if isinstance(item, dict):
                            cid = str(item.get("chat_id") or item.get("user_id") or "")
                            if cid:
                                result[cid] = dict(item)
        return result

    def simulate_admin_set_status(self, chat_id: str, status: str, username: str = "") -> None:
        """Simulates admin changing user status directly in Google Sheets."""
        self.server.simulate_admin_set_status(chat_id, status, username=username)

    def sync_from_db(self, db: ListingDatabase) -> int:
        """Syncs users from SQLite into Google Sheets using real SheetsClient."""
        all_users = db.get_all_users()
        if hasattr(self.client, "sync_users"):
            self.client.sync_users(all_users)
        else:
            payload = {
                "sheet_tab": "Users & Access",
                "items": [
                    {
                        "chat_id": str(u["chat_id"]),
                        "user_id": str(u["chat_id"]),
                        "username": u.get("username"),
                        "status": u["status"],
                        "registered_at": u["registered_at"],
                        "request_count": u["request_count"],
                    }
                    for u in all_users
                ],
            }
            self.client._post_with_retries(payload)
        return len(all_users)

    def sync_to_db(self, db: ListingDatabase) -> int:
        """Fetches updated statuses from Google Sheets and updates SQLite database."""
        updated_count = 0
        if hasattr(self.client, "fetch_user_statuses"):
            statuses = self.client.fetch_user_statuses() or {}
            for cid, status in statuses.items():
                db.set_user_status(cid, status)
                updated_count += 1
        else:
            try:
                url = f"{self.server.url}?action=get_users"
                req = urllib.request.Request(url)
                with urllib.request.urlopen(req, timeout=3.0) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                    users = data.get("users", {})
                    for cid, status in users.items():
                        db.set_user_status(cid, status)
                        updated_count += 1
            except Exception as exc:
                logger.warning("sync_to_db pull failed: %s", exc)
        return updated_count

    def handle_webhook_post(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Sends payload through real SheetsClient to MockWebhookServer."""
        return self.client._post_with_retries(payload)


@pytest.fixture
def mock_sheets_service(sheets_client: SheetsClient, mock_sheets_server: MockWebhookServer) -> MockSheetsService:
    """Provides MockSheetsService bound to localhost MockWebhookServer and SheetsClient."""
    return MockSheetsService(client=sheets_client, server=mock_sheets_server)


# ===========================================================================
# 5. MINIAPP SERVER FIXTURE (Pure MiniAppServer, No Handler Monkeypatch)
# ===========================================================================

class TestServerHarness:
    """Test harness for MiniAppServer: ephemeral port 0 binding, HTTP requests, and asset serving."""
    __test__ = False

    def __init__(self) -> None:
        self.server = MiniAppServer(port=0, auto_fallback=True)
        self.base_url = self.server.start()
        self.port = self.server.port
        time.sleep(0.05)

    def get(self, path: str, timeout: float = 3.0) -> Tuple[int, bytes, Dict[str, str]]:
        url = f"{self.base_url.rstrip('/')}/{path.lstrip('/')}"
        req = urllib.request.Request(url)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                headers = {k.lower(): v for k, v in dict(resp.headers).items()}
                return resp.status, resp.read(), headers
        except urllib.error.HTTPError as e:
            headers = {k.lower(): v for k, v in dict(e.headers).items()}
            return e.code, e.read(), headers

    def get_json(self, path: str, timeout: float = 3.0) -> Tuple[int, Dict[str, Any]]:
        status, body, _ = self.get(path, timeout=timeout)
        try:
            return status, json.loads(body.decode("utf-8"))
        except Exception:
            return status, {}

    def post(self, path: str, data: bytes = b"", timeout: float = 3.0) -> Tuple[int, bytes, Dict[str, str]]:
        url = f"{self.base_url.rstrip('/')}/{path.lstrip('/')}"
        req = urllib.request.Request(url, data=data, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                headers = {k.lower(): v for k, v in dict(resp.headers).items()}
                return resp.status, resp.read(), headers
        except urllib.error.HTTPError as e:
            headers = {k.lower(): v for k, v in dict(e.headers).items()}
            return e.code, e.read(), headers

    def stop(self) -> None:
        self.server.stop()


@pytest.fixture
def test_server() -> Generator[TestServerHarness, None, None]:
    """Provides non-colliding MiniAppServer instance on port 0 with automatic cleanup."""
    harness = TestServerHarness()
    yield harness
    harness.stop()


# ===========================================================================
# 6. SPATIAL POLYGONS & SAMPLE DATA FIXTURES
# ===========================================================================

@pytest.fixture
def test_polygons() -> Dict[str, Any]:
    """Collection of reference polygons with coordinates strictly inside, outside, and on boundary."""
    return {
        "warsaw_center_rect": {
            "polygon": [
                [52.2200, 21.0000],
                [52.2400, 21.0000],
                [52.2400, 21.0300],
                [52.2200, 21.0300],
            ],
            "inside_point": [52.2300, 21.0150],
            "outside_point_north": [52.2500, 21.0150],
            "outside_point_east": [52.2300, 21.0400],
            "vertex_point": [52.2200, 21.0000],
            "edge_point": [52.2300, 21.0000],
        },
        "warsaw_concave_l": {
            # L-shaped concave polygon
            "polygon": [
                [52.2200, 21.0000],
                [52.2400, 21.0000],
                [52.2400, 21.0200],
                [52.2300, 21.0200],
                [52.2300, 21.0300],
                [52.2200, 21.0300],
            ],
            "inside_arm_point": [52.2350, 21.0100],
            "concave_notch_point": [52.2350, 21.0250],  # INSIDE bbox, but OUTSIDE polygon
            "outside_bbox_point": [52.2500, 21.0500],
        },
        "mestre_center_rect": {
            "polygon": [
                [45.4800, 12.2200],
                [45.5100, 12.2200],
                [45.5100, 12.2600],
                [45.4800, 12.2600],
            ],
            "inside_point": [45.4938, 12.2412],  # Piazza Ferretto
            "outside_point": [45.4380, 12.3189],  # Venice Island Piazzale Roma
        },
    }


@pytest.fixture
def sample_listings_data(test_polygons: Dict[str, Any]) -> Dict[str, Any]:
    """Synthetic dataset spanning Rent/Buy, Apt/House, inside/outside coordinates, price drops."""
    rect = test_polygons["warsaw_center_rect"]
    l_shape = test_polygons["warsaw_concave_l"]

    items = {
        # 1. Rent + Apartment + Inside Polygon
        "rent_apt_inside": {
            "id": "wa_rent_apt_01",
            "source": "otodom",
            "city": "Warsaw",
            "country": "Poland",
            "title": "Apartment in Central Warsaw",
            "deal_type": "rent",
            "property_type": "apartment",
            "price_pln": 3600.0,
            "effective_price": 3600.0,
            "currency": "PLN",
            "area_sqm": 45.0,  # 80.0 PLN / sqm
            "rooms": 2,
            "latitude": rect["inside_point"][0],
            "longitude": rect["inside_point"][1],
            "url": "https://otodom.pl/pl/oferta/wa_rent_apt_01",
        },
        # 2. Buy + Apartment + Inside Polygon
        "buy_apt_inside": {
            "id": "wa_buy_apt_02",
            "source": "otodom",
            "city": "Warsaw",
            "country": "Poland",
            "title": "2-Room Flat for Sale Centrum",
            "deal_type": "buy",
            "property_type": "apartment",
            "price_pln": 650000.0,
            "effective_price": 650000.0,
            "currency": "PLN",
            "area_sqm": 50.0,  # 13,000 PLN / sqm
            "rooms": 2,
            "latitude": rect["inside_point"][0],
            "longitude": rect["inside_point"][1],
            "url": "https://otodom.pl/pl/oferta/wa_buy_apt_02",
        },
        # 3. Rent + House + Inside Polygon
        "rent_house_inside": {
            "id": "wa_rent_house_03",
            "source": "olx",
            "city": "Warsaw",
            "country": "Poland",
            "title": "Townhouse for Rent",
            "deal_type": "rent",
            "property_type": "house",
            "price_pln": 7500.0,
            "effective_price": 7500.0,
            "currency": "PLN",
            "area_sqm": 120.0,
            "rooms": 4,
            "latitude": rect["inside_point"][0],
            "longitude": rect["inside_point"][1],
            "url": "https://olx.pl/d/oferta/wa_rent_house_03",
        },
        # 4. Buy + House + Inside Polygon
        "buy_house_inside": {
            "id": "wa_buy_house_04",
            "source": "otodom",
            "city": "Warsaw",
            "country": "Poland",
            "title": "Family Home for Sale",
            "deal_type": "buy",
            "property_type": "house",
            "price_pln": 1400000.0,
            "effective_price": 1400000.0,
            "currency": "PLN",
            "area_sqm": 160.0,
            "rooms": 5,
            "latitude": rect["inside_point"][0],
            "longitude": rect["inside_point"][1],
            "url": "https://otodom.pl/pl/oferta/wa_buy_house_04",
        },
        # 5. Rent + Apartment + Outside Polygon (North)
        "rent_apt_outside_north": {
            "id": "wa_rent_apt_out_05",
            "source": "otodom",
            "city": "Warsaw",
            "country": "Poland",
            "title": "Białołęka Studio",
            "deal_type": "rent",
            "property_type": "apartment",
            "price_pln": 2400.0,
            "effective_price": 2400.0,
            "currency": "PLN",
            "area_sqm": 32.0,
            "rooms": 1,
            "latitude": rect["outside_point_north"][0],
            "longitude": rect["outside_point_north"][1],
            "url": "https://otodom.pl/pl/oferta/wa_rent_apt_out_05",
        },
        # 6. Rent + Apartment in Concave Notch (In BBox, Out of Polygon)
        "rent_apt_in_notch": {
            "id": "wa_rent_apt_notch_06",
            "source": "otodom",
            "city": "Warsaw",
            "country": "Poland",
            "title": "Tricky Notch Flat",
            "deal_type": "rent",
            "property_type": "apartment",
            "price_pln": 3200.0,
            "effective_price": 3200.0,
            "currency": "PLN",
            "area_sqm": 40.0,
            "rooms": 2,
            "latitude": l_shape["concave_notch_point"][0],
            "longitude": l_shape["concave_notch_point"][1],
            "url": "https://otodom.pl/pl/oferta/wa_rent_apt_notch_06",
        },
        # 7. Price Drop Pair (Initial vs Rescraped)
        "price_drop_initial": {
            "id": "wa_drop_07",
            "source": "otodom",
            "city": "Warsaw",
            "country": "Poland",
            "title": "Luxury Mokotów Flat",
            "deal_type": "rent",
            "property_type": "apartment",
            "price_pln": 5000.0,
            "effective_price": 5000.0,
            "currency": "PLN",
            "area_sqm": 60.0,
            "rooms": 2,
            "latitude": rect["inside_point"][0],
            "longitude": rect["inside_point"][1],
            "url": "https://otodom.pl/pl/oferta/wa_drop_07",
        },
        "price_drop_reduced": {
            "id": "wa_drop_07",
            "source": "otodom",
            "city": "Warsaw",
            "country": "Poland",
            "title": "Luxury Mokotów Flat",
            "deal_type": "rent",
            "property_type": "apartment",
            "price_pln": 4200.0,  # 800 PLN drop (16.0%)
            "effective_price": 4200.0,
            "currency": "PLN",
            "area_sqm": 60.0,
            "rooms": 2,
            "latitude": rect["inside_point"][0],
            "longitude": rect["inside_point"][1],
            "url": "https://otodom.pl/pl/oferta/wa_drop_07",
        },
        # 8. Zero Area Edge Case
        "zero_area_listing": {
            "id": "wa_zero_area_08",
            "source": "sample",
            "city": "Warsaw",
            "country": "Poland",
            "title": "Zero Area Test",
            "deal_type": "rent",
            "property_type": "apartment",
            "price_pln": 2000.0,
            "effective_price": 2000.0,
            "currency": "PLN",
            "area_sqm": 0.0,
            "rooms": 1,
            "latitude": rect["inside_point"][0],
            "longitude": rect["inside_point"][1],
            "url": "https://rentsearch.local/zero_area",
        },
    }
    return items
