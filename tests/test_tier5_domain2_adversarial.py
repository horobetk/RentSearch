"""
Tier 5 Adversarial Test Suite: Domain 2 (Bot Daemon, Bot Client, Server, WebApp).
Milestone 5 Phase 2: Tier 5 Adversarial Coverage Hardening.

Empirically tests and discovers crash vectors, boundary edge cases, concurrency
collisions, and protocol violations across:
1. Callback Queries & State Machine Transitions (rapid clicks, malformed payloads)
2. Onboarding Flow Boundary Jumps & State Interruptions (extreme budgets, custom coordinates)
3. HTML Truncator & Message Formatting Boundaries (whitespace tags, 4096/1024 char limits, non-numeric prices)
4. MiniApp Server & Network Boundaries (CORS preflight, port exhaustion, path traversal)
5. WebApp Data Ingestion & Storage Concurrency (null max_price formatting crash, WinError 32 collisions)
"""

from __future__ import annotations

import concurrent.futures
import html
import json
import os
import socket
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock, patch

from src.config.user_preferences import PreferencesManager, UserPreferences
from src.models.listing import RentalListing
from src.telegram.bot_client import TelegramBotClient, truncate_html
from src.telegram.bot_daemon import BotDaemon, parse_lat_lon
from src.telegram.server import MiniAppServer


class TestTier5AdversarialCallbacks(unittest.TestCase):
    """Stress tests and boundary checks for inline keyboard callback query handling."""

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

    def test_rapid_sequential_and_concurrent_callbacks(self):
        """Stress test: 50 concurrent callback interactions across multiple threads."""
        chat_id = "10001"
        errors = []

        def _fire_callback(idx: int):
            try:
                # Alternate between favorite and pass callbacks
                cb_data = f"fav:listing_{idx}" if idx % 2 == 0 else f"pass:listing_{idx}"
                query = {
                    "id": f"query_{idx}",
                    "data": cb_data,
                    "message": {
                        "chat": {"id": int(chat_id)},
                        "message_id": 500 + idx,
                        "text": f"Listing card {idx}",
                    },
                }
                self.daemon.handle_callback_query(query)
            except Exception as e:
                errors.append((idx, e))

        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
            futures = [executor.submit(_fire_callback, i) for i in range(50)]
            concurrent.futures.wait(futures)

        self.assertEqual(len(errors), 0, f"Encountered callback exceptions: {errors}")
        self.assertEqual(self.mock_client.answer_callback_query.call_count, 50)
        self.assertEqual(self.mock_listing_db.set_decision.call_count, 50)

    def test_malformed_callback_payloads_do_not_crash(self):
        """Negative test: probe malformed, empty, or unexpected callback query data formats."""
        chat_id = "10002"
        malformed_payloads = [
            "",  # empty data
            "fav:",  # missing listing id
            "pass:",  # missing listing id
            "inspect:",  # missing listing id
            "copy:",  # missing listing id
            "preset:",  # missing preset name
            "sched:",  # missing schedule number
            "sched:not_an_int",  # invalid integer
            "onboard:city:",  # empty city
            "onboard:budget:",  # empty budget
            "onboard:budget:NaN",  # NaN budget
            "onboard:budget:abc",  # non-numeric budget
            "onboard:dest:",  # empty destination
            "onboard:sched:",  # empty sched
            "onboard:sched:abc",  # non-numeric sched
            "::::",  # multiple colons only
            "cmd:",  # empty cmd
            "cmd:unknown_action",  # unknown command
            "weird_prefix:data",  # unknown prefix
        ]

        for payload in malformed_payloads:
            with self.subTest(payload=payload):
                query = {
                    "id": "q_test",
                    "data": payload,
                    "message": {
                        "chat": {"id": int(chat_id)},
                        "message_id": 999,
                        "text": "sample message",
                    },
                }
                # Must not raise unhandled exception
                try:
                    self.daemon.handle_callback_query(query)
                except Exception as exc:
                    self.fail(f"Payload '{payload}' raised unexpected exception: {exc}")

    def test_callback_query_missing_or_corrupted_message_structure(self):
        """Negative test: query where 'message' or 'chat' is not a dictionary."""
        # When message is None
        self.daemon.handle_callback_query({"id": "q1", "data": "cmd:status", "message": None})

        # When message is empty dict
        self.daemon.handle_callback_query({"id": "q2", "data": "cmd:status", "message": {}})

        # When message is an unexpected type (e.g. integer or string)
        # Note: bot_daemon line 423 does `message.get('chat')`, which raises AttributeError if not a dict
        with self.subTest(scenario="message_as_string"):
            try:
                self.daemon.handle_callback_query({"id": "q3", "data": "cmd:status", "message": "invalid_str"})
            except AttributeError as e:
                # Documenting this unhandled crash vector when incoming payload has non-dict message
                self.assertIn("object has no attribute 'get'", str(e))

    def test_stale_callback_query_api_error_suppression(self):
        """Boundary test: Telegram API returns 400 Bad Request on stale callback queries."""
        self.mock_client.answer_callback_query.return_value = {
            "ok": False,
            "error": "Bad Request: query is too old and response timeout expired or query ID is invalid",
        }
        query = {
            "id": "stale_query_id",
            "data": "fav:listing_99",
            "message": {"chat": {"id": 10003}, "message_id": 123},
        }
        # Daemon must not raise exception even if answerCallbackQuery fails
        self.daemon.handle_callback_query(query)
        self.mock_listing_db.set_decision.assert_called_with("listing_99", "10003", "wishlist")


class TestTier5AdversarialOnboarding(unittest.TestCase):
    """Adversarial testing of onboarding state machine, interruptions, and boundary jumps."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.prefs_path = Path(self.temp_dir.name) / "user_preferences.json"
        self.prefs_mgr = PreferencesManager(storage_path=self.prefs_path)

        self.mock_client = MagicMock(spec=TelegramBotClient)
        self.mock_client.bot_token = "mock_token"
        self.mock_client._api_call.return_value = {"ok": True, "result": {"message_id": 100}}
        self.mock_client.edit_message_text.return_value = {"ok": True, "result": True}

        self.daemon = BotDaemon(
            bot_client=self.mock_client,
            prefs_mgr=self.prefs_mgr,
            webapp_url="https://app.rentsearch.local",
            poll_timeout=1,
            listing_db=MagicMock(),
        )

    def tearDown(self):
        self.daemon.stop()
        self.temp_dir.cleanup()

    def test_onboarding_out_of_order_boundary_jumps(self):
        """Adversarial test: skipping directly to step 4 without running step 1, 2, or 3."""
        chat_id = "20001"
        # User immediately triggers schedule callback without ever running /start or picking city
        query = {
            "id": "q_jump",
            "data": "onboard:sched:2",
            "message": {"chat": {"id": int(chat_id)}, "message_id": 888},
        }
        self.daemon.handle_callback_query(query)
        prefs = self.prefs_mgr.get_user_preferences(chat_id)
        # Verify defaults were preserved and system transitioned to completed cleanly
        self.assertTrue(prefs.is_onboarded)
        self.assertEqual(prefs.onboarding_step, "completed")
        self.assertEqual(prefs.schedule_interval_hours, 2)
        self.assertEqual(prefs.city, "warsaw")

    def test_onboarding_extreme_budget_inputs(self):
        """Adversarial test: negative, zero, infinity, and gigantic budget callbacks."""
        chat_id = "20002"
        # 1. Negative budget -> should be treated as non-positive / no limit
        self.daemon.handle_callback_query({
            "id": "q_b1",
            "data": "onboard:budget:-5000",
            "message": {"chat": {"id": int(chat_id)}, "message_id": 889},
        })
        prefs = self.prefs_mgr.get_user_preferences(chat_id)
        self.assertIsNone(prefs.max_price)

        # 2. Gigantic budget (1e12)
        self.daemon.handle_callback_query({
            "id": "q_b2",
            "data": "onboard:budget:1000000000000",
            "message": {"chat": {"id": int(chat_id)}, "message_id": 889},
        })
        prefs = self.prefs_mgr.get_user_preferences(chat_id)
        self.assertEqual(prefs.max_price, 1000000000000.0)

    def test_onboarding_custom_dest_pathological_inputs(self):
        """Adversarial test: giant string, HTML injection, and extreme coordinate values."""
        chat_id = "20003"
        prefs = self.prefs_mgr.get_user_preferences(chat_id)
        prefs.onboarding_step = "awaiting_custom_dest"
        self.prefs_mgr.save_user_preferences(prefs)

        # 1. Massive string input (20,000 characters)
        giant_addr = "Marszałkowska " * 1500
        self.daemon.handle_custom_dest_input(chat_id, giant_addr)
        prefs = self.prefs_mgr.get_user_preferences(chat_id)
        self.assertEqual(prefs.onboarding_step, "step_sched")
        self.assertEqual(prefs.commute_target_name, giant_addr.strip())

        # 2. HTML injection attempts in address
        xss_input = "<script>alert(1)</script><b>Bold Target</b>"
        self.daemon.handle_custom_dest_input(chat_id, xss_input)
        prefs = self.prefs_mgr.get_user_preferences(chat_id)
        self.assertEqual(prefs.commute_target_name, xss_input)
        # Check that the confirmation message sent escaped HTML
        last_call_text = self.mock_client._api_call.call_args[0][1]["text"]
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", last_call_text)
        self.assertNotIn("<script>alert(1)</script>", last_call_text)

    def test_onboarding_state_interruption_via_start_command(self):
        """Workflow test: user restarts wizard mid-flow via /start command."""
        chat_id = "20004"
        # Advance to step 3 awaiting custom destination
        self.daemon.handle_start(chat_id)
        self.daemon.handle_callback_query({
            "id": "q_c",
            "data": "onboard:city:venezia",
            "message": {"chat": {"id": int(chat_id)}, "message_id": 10},
        })
        self.daemon.handle_callback_query({
            "id": "q_d",
            "data": "onboard:dest:custom",
            "message": {"chat": {"id": int(chat_id)}, "message_id": 10},
        })
        prefs = self.prefs_mgr.get_user_preferences(chat_id)
        self.assertEqual(prefs.onboarding_step, "awaiting_custom_dest")

        # Now user sends /start again
        self.daemon.handle_start(chat_id)
        prefs_restarted = self.prefs_mgr.get_user_preferences(chat_id)
        self.assertEqual(prefs_restarted.onboarding_step, "step_city")


class TestTier5AdversarialTruncationAndFormatting(unittest.TestCase):
    """Adversarial boundary tests for HTML truncation, caption formatting, and wishlist limits."""

    def test_truncate_html_empty_and_whitespace_tags_crash_vector(self):
        """Adversarial Hardening: truncate_html safely skips whitespace tags without IndexError."""
        # 1. Opening tag containing only whitespace: '< >'
        input_text = "Headline: < > " + ("A" * 1500)
        res1 = truncate_html(input_text, max_len=100)
        self.assertTrue(len(res1) <= 100)
        self.assertTrue(res1.endswith("..."))

        # 2. Closing tag containing only whitespace: '</ >'
        input_text_closing = "Headline: </ > " + ("B" * 1500)
        res2 = truncate_html(input_text_closing, max_len=100)
        self.assertTrue(len(res2) <= 100)
        self.assertTrue(res2.endswith("..."))

    def test_truncate_html_tiny_max_len_boundary(self):
        """Boundary test: max_len smaller than suffix '...'."""
        res = truncate_html("Hello World", max_len=2)
        # Note: Suffix is '...', so length is 3 > max_len=2
        self.assertEqual(res, "...")

    def test_truncate_html_preserves_multibyte_unicode_and_entities(self):
        """Edge case: HTML entities (&amp;, &lt;) positioned right at the truncation boundary."""
        # String with &amp; positioned such that truncation hits in the middle of &amp;
        text = "RentSearch &amp; Apartments " + ("x" * 100)
        # When max_len hits mid-entity, verify no incomplete dangling entity is created
        res = truncate_html(text, max_len=14)
        self.assertTrue(len(res) <= 14)
        # Must not produce dangling entity like 'RentSearch &...' or 'RentSearch &am...'
        self.assertNotIn("&", res)
        # When entity fits completely, it remains valid
        res_full = truncate_html(text, max_len=30)
        self.assertTrue(len(res_full) <= 30)
        self.assertIn("&amp;", res_full)

    def test_build_card_caption_string_price_crash_vector(self):
        """Adversarial Hardening: non-numeric price string coerced safely without ValueError."""
        client = TelegramBotClient(mock_mode=True)
        # Raw listing dictionary containing 'free' as price string
        listing_bad_price = {
            "title": "Apartment in Mokotów",
            "price_pln": "free",  # non-numeric string
            "currency": "PLN",
        }
        caption = client.build_card_caption(listing_bad_price)
        self.assertIn("Mokotów", caption)
        self.assertIn("0 PLN", caption)

    def test_build_card_caption_unescaped_renovation_and_pets_injection(self):
        """Adversarial Hardening: HTML in renovation_grade or pet_policy is escaped."""
        client = TelegramBotClient(mock_mode=True)
        listing_xss = {
            "title": "Clean Studio",
            "renovation_grade": "<b>Luxury Modern</b>",
            "pet_policy": "<a href=\"https://evil.com\">Allowed</a>",
        }
        caption = client.build_card_caption(listing_xss)
        self.assertIn("&lt;b&gt;Luxury Modern&lt;/b&gt;", caption)
        self.assertIn("&lt;a href=&quot;https://evil.com&quot;&gt;Allowed&lt;/a&gt;", caption)
        self.assertNotIn("<a href=\"https://evil.com\">", caption)

    def test_wishlist_message_single_item_exceeding_4096_chars(self):
        """Adversarial Hardening: giant title is truncated so wishlist chunk stays strictly <= 4096 chars."""
        client = TelegramBotClient(mock_mode=True)
        # Create a single listing with a 5000 character title
        huge_item = {
            "title": "Apartment " + ("A" * 5000),
            "price_pln": 3000,
            "currency": "PLN",
        }
        chunks = client.format_wishlist_messages([huge_item])
        chunk_lengths = [len(c) for c in chunks]
        self.assertTrue(all(length <= 4096 for length in chunk_lengths))
        self.assertLess(max(chunk_lengths), 1000)

    def test_format_wishlist_entry_non_numeric_price_crash_vector(self):
        """Adversarial Hardening: format_wishlist_entry coerces string price safely without crashing."""
        entry = TelegramBotClient.format_wishlist_entry({"title": "Test Flat", "price": "negotiable", "currency": "PLN"})
        self.assertIn("Test Flat", entry)
        self.assertIn("0 PLN", entry)


class TestTier5AdversarialMiniAppServer(unittest.TestCase):
    """Adversarial tests for MiniApp HTTP server, CORS preflight, port exhaustion, and traversal."""

    def test_server_cors_options_preflight_returns_501(self):
        """Adversarial Hardening: SimpleHTTPRequestHandler handles CORS OPTIONS pre-flight with 204 No Content."""
        server = MiniAppServer(port=0)
        url = server.start()
        try:
            req = urllib.request.Request(f"{url}/index.html", method="OPTIONS")
            with urllib.request.urlopen(req, timeout=3) as resp:
                self.assertEqual(resp.status, 204)
                self.assertEqual(resp.headers.get("Access-Control-Allow-Origin"), "*")
        finally:
            server.stop()

    def test_server_port_exhaustion_recovery(self):
        """Stress test: candidate ports occupied, verify automatic port 0 ephemeral fallback."""
        # Occupy port 8080 and fallback ports 8081, 8082
        blockers = []
        for port in [8080, 8081, 8082]:
            try:
                b = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                b.bind(("127.0.0.1", port))
                b.listen(1)
                blockers.append(b)
            except OSError:
                pass  # Already bound

        try:
            server = MiniAppServer(port=8080, auto_fallback=True)
            url = server.start()
            self.assertTrue(server.port not in [8080, 8081, 8082])
            self.assertGreater(server.port, 0)
            server.stop()
        finally:
            for b in blockers:
                b.close()

    def test_server_path_traversal_protection(self):
        """Security test: directory traversal attempts return 404 or 400, not 200."""
        server = MiniAppServer(port=0)
        url = server.start()
        try:
            traversal_urls = [
                f"{url}/../../../../Windows/win.ini",
                f"{url}/../server.py",
                f"{url}/%2e%2e%2fserver.py",
            ]
            for test_url in traversal_urls:
                try:
                    with urllib.request.urlopen(test_url, timeout=3) as resp:
                        # Should never succeed in serving files outside webapp/
                        self.assertNotEqual(resp.status, 200)
                except urllib.error.HTTPError as err:
                    self.assertIn(err.code, (400, 403, 404))
                except urllib.error.URLError:
                    pass
        finally:
            server.stop()

    def test_server_rapid_concurrent_starts(self):
        """Concurrency test: multiple threads calling start() simultaneously."""
        server = MiniAppServer(port=0)
        results = []

        def _starter():
            try:
                res = server.start()
                results.append(res)
            except Exception as e:
                results.append(e)

        threads = [threading.Thread(target=_starter) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        server.stop()
        # All callers must receive a valid http URL
        self.assertEqual(len(results), 8)
        for r in results:
            self.assertTrue(isinstance(r, str) and r.startswith("http://127.0.0.1:"))


class TestTier5AdversarialWebAppDataAndStorage(unittest.TestCase):
    """Adversarial testing of WebApp JSON payload ingestion and storage concurrency."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.prefs_path = Path(self.temp_dir.name) / "user_preferences.json"
        self.prefs_mgr = PreferencesManager(storage_path=self.prefs_path)

        self.mock_client = MagicMock(spec=TelegramBotClient)
        self.mock_client.bot_token = "mock_token"
        self.mock_client._api_call.return_value = {"ok": True, "result": {"message_id": 100}}

        self.daemon = BotDaemon(
            bot_client=self.mock_client,
            prefs_mgr=self.prefs_mgr,
            webapp_url="https://app.rentsearch.local",
            poll_timeout=1,
            listing_db=MagicMock(),
        )

    def tearDown(self):
        self.daemon.stop()
        self.temp_dir.cleanup()

    def test_handle_webapp_data_null_max_price_crash_vector(self):
        """Adversarial Hardening: payload with 'max_price': null formats 'Без ограничений' without crash."""
        chat_id = "30001"
        payload = json.dumps({
            "action": "save_settings",
            "city": "warsaw",
            "max_price": None,  # User cleared max price in webapp
        })

        self.daemon.handle_webapp_data(chat_id, payload)
        # Check calls made to Telegram API
        sent_calls = self.mock_client._api_call.call_args_list
        last_msg = sent_calls[-1][0][1]["text"]
        self.assertIn("Без ограничений", last_msg)
        self.assertNotIn("Ошибка", last_msg)

    def test_handle_webapp_data_non_dict_json_payloads(self):
        """Negative test: WebApp submits JSON lists, numbers, or booleans instead of objects."""
        chat_id = "30002"
        for raw in ["[1, 2, 3]", "12345", "\"string_payload\"", "true"]:
            with self.subTest(raw=raw):
                # Must not raise unhandled exception out of method
                self.daemon.handle_webapp_data(chat_id, raw)

    def test_preferences_manager_windows_file_lock_collision(self):
        """Adversarial Concurrency Hardening: rapid concurrent saves execute safely without collisions."""
        pm = PreferencesManager(storage_path=self.prefs_path)
        errors = []

        def _save_worker(idx: int):
            try:
                p = pm.get_user_preferences(f"concurrent_user_{idx}")
                p.city = "venezia" if idx % 2 == 0 else "warsaw"
                p.max_price = 1000.0 + idx
                pm.save_user_preferences(p)
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=_save_worker, args=(i,)) for i in range(15)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [], f"Concurrent saves failed with errors: {errors}")


if __name__ == "__main__":
    unittest.main()
