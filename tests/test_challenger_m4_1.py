"""
Challenger M4.1 Adversarial Stress Test Suite (tests/test_challenger_m4_1.py)
Empirical verification and stress testing of Google Sheets synchronization and mock server:
1. Vector 1: Redirect Loops, Multi-Hop Chains & Redirect Timeouts
2. Vector 2: Transient Network Faults & Dynamic Recovery (HTTP 429, 500, 502, 503, 504)
3. Vector 3: Non-Retriable Errors (HTTP 400, 401, 403, 404 Fast Fail Enforcement)
4. Vector 4: Latency & Timeout Enforcement
5. Vector 5: Concurrency & Thread-Safety Stress (Direct 200, 302 Redirect, Shared Client)
6. Vector 6: Malformed Server Responses & Payload Boundary Handling
7. Vector 7: Partitioning Fault Isolation & Formula Injection Hardening
"""

from __future__ import annotations

import concurrent.futures
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import logging
import threading
import time
import unittest
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, urlparse

import requests

from src.export.mock_webhook_server import MockWebhookServer
from src.export.sheets_client import SheetsClient, sync_listings
from src.models.listing import (
    CostBreakdown,
    EnrichedListing,
    GeoEnrichment,
    MultimodalAnalysis,
    RentalListing,
)

# Suppress verbose client logging during intentional failure stress runs
logging.getLogger("rentsearch.export.sheets_client").setLevel(logging.CRITICAL)


# =============================================================================
# Helper Test Fixtures & Specialized HTTP Servers
# =============================================================================

def make_test_listing(
    listing_id: str = "stress_01",
    country: str = "Poland",
    city: str = "Warsaw",
    price: float = 3000.0,
    title: str = "Stress Test Listing",
) -> EnrichedListing:
    """Creates a hermetic test EnrichedListing fixture."""
    is_poland = country.lower() == "poland"
    raw = RentalListing(
        id=listing_id,
        source="stress_harness",
        country=country,
        city=city,
        title=title,
        url=f"https://example.com/listings/{listing_id}",
        price_pln=price if is_poland else None,
        price_eur=price if not is_poland else None,
        area_sqm=45.0,
        rooms=2,
        latitude=52.23 if is_poland else 45.49,
        longitude=21.01 if is_poland else 12.24,
        description="Empirical challenger test listing description",
        photos=[],
    )
    return EnrichedListing(
        **raw.model_dump(),
        geo=GeoEnrichment(
            city_center_distance_km=2.0,
            city_center_duration_min=10.0,
            nearest_supermarket_name="Biedronka" if is_poland else "Conad",
            nearest_supermarket_distance_m=150.0,
            nearest_supermarket_walk_min=2.0,
            parks_count_within_1km=3,
            schools_count_within_1km=2,
            transit_distance_m=100.0,
            hazard_flags=[],
            hazard_count=0,
        ),
        ai=MultimodalAnalysis(
            base_rent=price,
            admin_fee=300.0 if is_poland else 50.0,
            estimated_utilities=150.0 if is_poland else 80.0,
            true_total_monthly_cost=price + (450.0 if is_poland else 130.0),
            renovation_grade="High",
            pet_policy="Allowed",
            lease_terms="12 months",
            red_flags=[],
            suitability_score=85,
            summary="High quality stress test unit",
            cost_breakdown=CostBreakdown(
                base_rent=price,
                admin_fee=300.0 if is_poland else 50.0,
                estimated_utilities=150.0 if is_poland else 80.0,
                true_total_monthly_cost=price + (450.0 if is_poland else 130.0),
                currency="PLN" if is_poland else "EUR",
            ),
        ),
        processed_at=datetime.now(timezone.utc),
    )


class EphemeralServerHelper:
    """Context manager for running custom BaseHTTPRequestHandler instances on ephemeral port 0."""

    def __init__(self, handler_cls: type[BaseHTTPRequestHandler]) -> None:
        self.server = HTTPServer(("127.0.0.1", 0), handler_cls)
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.thread: Optional[threading.Thread] = None

    def __enter__(self) -> EphemeralServerHelper:
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        try:
            self.server.shutdown()
            self.server.server_close()
        except Exception:
            pass
        if self.thread and self.thread.is_alive():
            self.thread.join(timeout=1.0)


# =============================================================================
# Vector 1: Redirect Loops, Multi-Hop Chains & Redirect Timeouts
# =============================================================================

class RedirectLoopHandler(BaseHTTPRequestHandler):
    """Handler creating an intentional infinite 302 redirect cycle."""

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def do_POST(self) -> None:
        self.send_response(302)
        self.send_header("Location", f"http://127.0.0.1:{self.server.server_address[1]}/loop1")
        self.end_headers()

    def do_GET(self) -> None:
        target = "/loop2" if self.path == "/loop1" else "/loop1"
        self.send_response(302)
        self.send_header("Location", f"http://127.0.0.1:{self.server.server_address[1]}{target}")
        self.end_headers()


class MultiHopHandler(BaseHTTPRequestHandler):
    """Handler implementing a multi-hop 302 chain (POST -> hop1 -> hop2 -> final 200)."""

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def do_POST(self) -> None:
        self.send_response(302)
        self.send_header("Location", f"http://127.0.0.1:{self.server.server_address[1]}/hop1")
        self.end_headers()

    def do_GET(self) -> None:
        port = self.server.server_address[1]
        if self.path == "/hop1":
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{port}/hop2")
            self.end_headers()
        elif self.path == "/hop2":
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{port}/final")
            self.end_headers()
        elif self.path == "/final":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"status": "success", "rows_added": 1}).encode("utf-8"))


class RedirectTimeoutHandler(BaseHTTPRequestHandler):
    """Handler where POST redirects to a slow GET endpoint that exceeds client timeout."""

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def do_POST(self) -> None:
        self.send_response(302)
        self.send_header("Location", f"http://127.0.0.1:{self.server.server_address[1]}/slow_echo")
        self.end_headers()

    def do_GET(self) -> None:
        time.sleep(0.5)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b"{\"status\": \"success\", \"rows_added\": 1}")


class TestChallengerRedirectStress(unittest.TestCase):
    """Stress tests verifying redirect loops, multi-hop chains, and redirect timeouts."""

    def test_single_302_redirect_preserves_payload(self) -> None:
        """Verifies single 302 redirect correctly routes to echo and parses response."""
        listing = make_test_listing("redir_01")
        with MockWebhookServer(simulate_redirect=True) as server:
            client = SheetsClient(webhook_url=server.url)
            res = client.sync([listing])
            self.assertEqual(res["status"], "success")
            self.assertEqual(res["total_synced"], 1)
            self.assertEqual(len(server.received_payloads), 1)
            self.assertEqual(len(server.received_requests), 2)  # 1 POST + 1 GET

    def test_multihop_302_redirect_chain_succeeds(self) -> None:
        """Verifies 3-hop redirect chain (POST -> hop1 -> hop2 -> final 200) resolves successfully."""
        listing = make_test_listing("multihop_01")
        with EphemeralServerHelper(MultiHopHandler) as helper:
            client = SheetsClient(webhook_url=f"{helper.url}/start")
            res = client.sync([listing])
            self.assertEqual(res["status"], "success")
            self.assertEqual(res["total_synced"], 1)

    def test_redirect_loop_fails_cleanly_without_hang(self) -> None:
        """Verifies infinite 302 redirect cycle terminates promptly, reporting error without hanging."""
        listing = make_test_listing("loop_01")
        with EphemeralServerHelper(RedirectLoopHandler) as helper:
            client = SheetsClient(webhook_url=f"{helper.url}/start", max_retries=2, backoff_factor=0.01)
            start_t = time.monotonic()
            res = client.sync([listing])
            elapsed = time.monotonic() - start_t

            self.assertLess(elapsed, 5.0, "Redirect loop should terminate quickly")
            self.assertEqual(res["status"], "error")
            self.assertEqual(res["total_synced"], 0)
            self.assertIn("Poland (Warszawa)", res["partitions"])
            self.assertIn("redirect", res["partitions"]["Poland (Warszawa)"]["error"].lower())

    def test_redirect_target_timeout_retries_and_handles(self) -> None:
        """Verifies when redirect target is unresponsive, client enforces timeout cleanly."""
        listing = make_test_listing("timeout_01")
        with EphemeralServerHelper(RedirectTimeoutHandler) as helper:
            client = SheetsClient(
                webhook_url=f"{helper.url}/start",
                timeout=0.1,
                max_retries=2,
                backoff_factor=0.01,
            )
            res = client.sync([listing])
            self.assertEqual(res["status"], "error")
            self.assertEqual(res["total_synced"], 0)
            self.assertIn("timed out", res["partitions"]["Poland (Warszawa)"]["error"].lower())


# =============================================================================
# Vector 2: Transient Network Faults & Dynamic Recovery
# =============================================================================

class DynamicFaultHandler(BaseHTTPRequestHandler):
    """Handler returning transient error codes on attempt 1, then recovering with 200 on attempt 2."""

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def do_POST(self) -> None:
        server: Any = self.server
        with server.lock:
            server.request_count += 1
            current_count = server.request_count

        if current_count <= server.fault_attempts:
            self.send_response(server.fault_code)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(
                json.dumps({"status": "error", "message": f"Transient HTTP {server.fault_code}"}).encode("utf-8")
            )
        else:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"status": "success", "rows_added": 1}).encode("utf-8"))


class DynamicFaultServer(HTTPServer):
    def __init__(self, fault_code: int, fault_attempts: int = 1) -> None:
        self.fault_code = fault_code
        self.fault_attempts = fault_attempts
        self.request_count = 0
        self.lock = threading.Lock()
        super().__init__(("127.0.0.1", 0), DynamicFaultHandler)


class TestChallengerTransientNetworkFaults(unittest.TestCase):
    """Stress tests verifying dynamic recovery across retriable HTTP status codes (429, 500, 502, 503, 504)."""

    def _run_dynamic_recovery_test(self, fault_code: int) -> None:
        server = DynamicFaultServer(fault_code=fault_code, fault_attempts=1)
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            port = server.server_address[1]
            client = SheetsClient(
                webhook_url=f"http://127.0.0.1:{port}",
                max_retries=3,
                backoff_factor=0.01,
            )
            listing = make_test_listing(f"fault_{fault_code}")
            res = client.sync([listing])

            self.assertEqual(res["status"], "success")
            self.assertEqual(res["total_synced"], 1)
            self.assertEqual(server.request_count, 2, f"Should have retried once after HTTP {fault_code}")
        finally:
            server.shutdown()
            server.server_close()

    def test_dynamic_recovery_http_429(self) -> None:
        """Verifies HTTP 429 (Rate Limit) retries and recovers on second attempt."""
        self._run_dynamic_recovery_test(429)

    def test_dynamic_recovery_http_500(self) -> None:
        """Verifies HTTP 500 (Internal Server Error) retries and recovers on second attempt."""
        self._run_dynamic_recovery_test(500)

    def test_dynamic_recovery_http_502(self) -> None:
        """Verifies HTTP 502 (Bad Gateway) retries and recovers on second attempt."""
        self._run_dynamic_recovery_test(502)

    def test_dynamic_recovery_http_503(self) -> None:
        """Verifies HTTP 503 (Service Unavailable) retries and recovers on second attempt."""
        self._run_dynamic_recovery_test(503)

    def test_dynamic_recovery_http_504(self) -> None:
        """Verifies HTTP 504 (Gateway Timeout) retries and recovers on second attempt."""
        self._run_dynamic_recovery_test(504)

    def test_persistent_500_exhausts_max_retries_and_reports_error(self) -> None:
        """Verifies persistent HTTP 500 error attempts exactly max_retries times then fails cleanly."""
        with MockWebhookServer(error_status=500, error_message="Persistent 500") as server:
            client = SheetsClient(
                webhook_url=server.url,
                max_retries=3,
                backoff_factor=0.01,
            )
            listing = make_test_listing("persist_500")
            res = client.sync([listing])

            self.assertEqual(res["status"], "error")
            self.assertEqual(res["total_synced"], 0)
            self.assertEqual(len(server.received_requests), 3, "Persistent error must retry exactly max_retries=3 times")


# =============================================================================
# Vector 3: Non-Retriable Errors & Fast-Fail Boundary (EXPOSES BUG 1)
# =============================================================================

class FixedStatusHandler(BaseHTTPRequestHandler):
    """Handler returning a constant HTTP error code and counting request attempts."""

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def do_POST(self) -> None:
        server: Any = self.server
        with server.lock:
            server.request_count += 1
        self.send_response(server.status_code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(
            json.dumps({"status": "error", "message": f"Client error {server.status_code}"}).encode("utf-8")
        )


class FixedStatusServer(HTTPServer):
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code
        self.request_count = 0
        self.lock = threading.Lock()
        super().__init__(("127.0.0.1", 0), FixedStatusHandler)


class TestChallengerNonRetriableErrors(unittest.TestCase):
    """
    Stress tests verifying that non-retriable client errors (HTTP 400, 401, 403, 404)
    fail immediately on attempt 1 without executing retries.
    """

    def _assert_non_retriable_fails_immediately(self, status_code: int) -> None:
        server = FixedStatusServer(status_code=status_code)
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            port = server.server_address[1]
            client = SheetsClient(
                webhook_url=f"http://127.0.0.1:{port}",
                max_retries=3,
                backoff_factor=0.01,
            )
            listing = make_test_listing(f"non_retriable_{status_code}")
            res = client.sync([listing])

            self.assertEqual(res["status"], "error")
            self.assertEqual(res["total_synced"], 0)

            # CRITICAL ADVERSARIAL ASSERTION:
            # Objective 3 explicitly commands: "Verify that HTTP 400, 401, 403, 404 fail immediately without retrying all 3 times."
            # In buggy implementation, resp.raise_for_status() raises requests.exceptions.HTTPError which is caught by the retry block,
            # resulting in server.request_count == 3 instead of 1.
            self.assertEqual(
                server.request_count,
                1,
                f"HTTP {status_code} is a non-retriable client error and must fail on attempt 1 without retries, but was retried {server.request_count} times!",
            )
        finally:
            server.shutdown()
            server.server_close()

    def test_non_retriable_400_bad_request_fails_immediately(self) -> None:
        """Verifies HTTP 400 Bad Request fails immediately without wasting 3 retries."""
        self._assert_non_retriable_fails_immediately(400)

    def test_non_retriable_401_unauthorized_fails_immediately(self) -> None:
        """Verifies HTTP 401 Unauthorized fails immediately without wasting 3 retries."""
        self._assert_non_retriable_fails_immediately(401)

    def test_non_retriable_403_forbidden_fails_immediately(self) -> None:
        """Verifies HTTP 403 Forbidden fails immediately without wasting 3 retries."""
        self._assert_non_retriable_fails_immediately(403)

    def test_non_retriable_404_not_found_fails_immediately(self) -> None:
        """Verifies HTTP 404 Not Found fails immediately without wasting 3 retries."""
        self._assert_non_retriable_fails_immediately(404)


# =============================================================================
# Vector 4: Latency & Timeout Enforcement
# =============================================================================

class TestChallengerLatencyAndTimeout(unittest.TestCase):
    """Stress tests verifying timeout enforcement under latency injection."""

    def test_server_latency_exceeding_timeout_triggers_timeout(self) -> None:
        """Verifies mock server with latency > timeout triggers Timeout error cleanly."""
        with MockWebhookServer(latency_sec=0.4) as server:
            client = SheetsClient(
                webhook_url=server.url,
                timeout=0.1,
                max_retries=2,
                backoff_factor=0.01,
            )
            listing = make_test_listing("latency_exceed")
            res = client.sync([listing])

            self.assertEqual(res["status"], "error")
            self.assertEqual(res["total_synced"], 0)
            self.assertIn("timed out", res["partitions"]["Poland (Warszawa)"]["error"].lower())

    def test_server_latency_within_timeout_succeeds(self) -> None:
        """Verifies mock server with latency < timeout succeeds without false positive timeouts."""
        with MockWebhookServer(latency_sec=0.05) as server:
            client = SheetsClient(
                webhook_url=server.url,
                timeout=0.8,
                max_retries=2,
                backoff_factor=0.01,
            )
            listing = make_test_listing("latency_ok")
            res = client.sync([listing])

            self.assertEqual(res["status"], "success")
            self.assertEqual(res["total_synced"], 1)


# =============================================================================
# Vector 5: Concurrency & Thread-Safety Stress
# =============================================================================

class TestChallengerConcurrencyStress(unittest.TestCase):
    """Stress tests verifying client thread safety and concurrent mock server load."""

    def test_concurrent_threads_direct_200_sync(self) -> None:
        """Runs 16 concurrent client threads syncing simultaneously in direct 200 mode."""
        concurrency = 16
        with MockWebhookServer() as server:
            def _worker(idx: int) -> Dict[str, Any]:
                client = SheetsClient(webhook_url=server.url, timeout=5.0)
                listing = make_test_listing(f"concurrent_direct_{idx}")
                return client.sync([listing])

            with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as executor:
                futures = [executor.submit(_worker, i) for i in range(concurrency)]
                results = [f.result() for f in concurrent.futures.as_completed(futures)]

            self.assertEqual(len(results), concurrency)
            self.assertTrue(all(r["status"] == "success" for r in results))
            self.assertEqual(sum(r["total_synced"] for r in results), concurrency)
            self.assertEqual(len(server.received_payloads), concurrency)

    def test_concurrent_threads_302_redirect_sync(self) -> None:
        """Runs 16 concurrent client threads syncing simultaneously in 302 redirect mode."""
        concurrency = 16
        with MockWebhookServer(simulate_redirect=True) as server:
            def _worker(idx: int) -> Dict[str, Any]:
                client = SheetsClient(webhook_url=server.url, timeout=5.0)
                listing = make_test_listing(f"concurrent_redir_{idx}")
                return client.sync([listing])

            with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as executor:
                futures = [executor.submit(_worker, i) for i in range(concurrency)]
                results = [f.result() for f in concurrent.futures.as_completed(futures)]

            self.assertEqual(len(results), concurrency)
            self.assertTrue(all(r["status"] == "success" for r in results))
            self.assertEqual(sum(r["total_synced"] for r in results), concurrency)
            self.assertEqual(len(server.received_payloads), concurrency)
            # Each sync triggers 1 POST + 1 GET to echo endpoint
            self.assertEqual(len(server.received_requests), concurrency * 2)

    def test_concurrent_shared_client_instance(self) -> None:
        """Reuses a single shared SheetsClient instance across 16 concurrent threads."""
        concurrency = 16
        with MockWebhookServer() as server:
            shared_client = SheetsClient(webhook_url=server.url, timeout=5.0)

            def _worker(idx: int) -> Dict[str, Any]:
                listing = make_test_listing(f"shared_client_{idx}")
                return shared_client.sync([listing])

            with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as executor:
                futures = [executor.submit(_worker, i) for i in range(concurrency)]
                results = [f.result() for f in concurrent.futures.as_completed(futures)]

            self.assertEqual(len(results), concurrency)
            self.assertTrue(all(r["status"] == "success" for r in results))
            self.assertEqual(sum(r["total_synced"] for r in results), concurrency)


# =============================================================================
# Vector 6: Malformed Server Responses & Payload Boundary Handling (EXPOSES BUG 2)
# =============================================================================

class MalformedResponseHandler(BaseHTTPRequestHandler):
    """Handler returning non-JSON payloads or Apps Script custom error envelopes."""

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def do_POST(self) -> None:
        server: Any = self.server
        mode = getattr(server, "mode", "html")
        self.send_response(200)

        if mode == "html":
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"<html><body>Google Accounts Login Required</body></html>")
        elif mode == "empty":
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b"")
        elif mode == "truncated":
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b"{\"status\": \"suc")
        elif mode == "script_error":
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b"{\"status\": \"error\", \"message\": \"Custom Apps Script exception\"}")


class MalformedResponseServer(HTTPServer):
    def __init__(self, mode: str) -> None:
        self.mode = mode
        super().__init__(("127.0.0.1", 0), MalformedResponseHandler)


class TestChallengerMalformedServerPayloads(unittest.TestCase):
    """Stress tests verifying handling of corrupted server responses and mock server robustness."""

    def _assert_malformed_response_handled_cleanly(self, mode: str) -> None:
        server = MalformedResponseServer(mode=mode)
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            port = server.server_address[1]
            client = SheetsClient(
                webhook_url=f"http://127.0.0.1:{port}",
                max_retries=2,
                backoff_factor=0.01,
            )
            listing = make_test_listing(f"malformed_{mode}")
            res = client.sync([listing])

            self.assertEqual(res["status"], "error")
            self.assertEqual(res["total_synced"], 0)
        finally:
            server.shutdown()
            server.server_close()

    def test_malformed_response_html_login_page(self) -> None:
        """Verifies HTML response (e.g. Google Login redirect wall) is treated as non-retriable error."""
        self._assert_malformed_response_handled_cleanly("html")

    def test_malformed_response_empty_body(self) -> None:
        """Verifies empty HTTP 200 body is treated as non-retriable JSON parse error."""
        self._assert_malformed_response_handled_cleanly("empty")

    def test_malformed_response_truncated_json(self) -> None:
        """Verifies truncated JSON stream is caught cleanly without uncaught crash."""
        self._assert_malformed_response_handled_cleanly("truncated")

    def test_malformed_response_apps_script_error(self) -> None:
        """Verifies Apps Script error envelope (status=error) is extracted and reported."""
        server = MalformedResponseServer(mode="script_error")
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            port = server.server_address[1]
            client = SheetsClient(
                webhook_url=f"http://127.0.0.1:{port}",
                max_retries=2,
                backoff_factor=0.01,
            )
            listing = make_test_listing("script_err")
            res = client.sync([listing])

            self.assertEqual(res["status"], "error")
            err_msg = res["partitions"]["Poland (Warszawa)"]["error"]
            self.assertIn("Custom Apps Script exception", err_msg)
        finally:
            server.shutdown()
            server.server_close()

    def test_mock_server_json_array_payload_handling(self) -> None:
        """
        Verifies MockWebhookServer handles valid JSON array payloads without crashing with AttributeError.
        CRITICAL BUG CHECK: MockWebhookServer lines 71-73 execute payload.get('items'), which crashes with
        AttributeError when payload is a JSON list (e.g. `[{"id": "item_1"}]`), abruptly terminating the connection.
        """
        with MockWebhookServer() as server:
            # Post a JSON list instead of a dict
            resp = requests.post(server.url, json=[{"id": "array_item_1"}], timeout=2.0)
            self.assertIn(
                resp.status_code,
                (200, 400),
                f"MockWebhookServer must return clean HTTP 200 or 400 on array payload, but got HTTP {resp.status_code}",
            )


# =============================================================================
# Vector 7: Partitioning Fault Isolation & Formula Injection Hardening
# =============================================================================

class SelectiveFailHandler(BaseHTTPRequestHandler):
    """Handler failing only for Italy tab requests and succeeding for Poland."""

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def do_POST(self) -> None:
        content_length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(content_length).decode("utf-8"))
        tab_name = body.get("sheet_tab", "")

        if "Italy" in tab_name:
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b"{\"status\": \"error\", \"message\": \"Italy tab failed\"}")
        else:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b"{\"status\": \"success\", \"rows_added\": 1}")


class TestChallengerPartitionAndFormulaRobustness(unittest.TestCase):
    """Stress tests verifying partial failure isolation and formula injection sanitization."""

    def test_partial_failure_when_one_country_fails(self) -> None:
        """Verifies overall status is 'partial_failure' when Poland succeeds but Italy fails."""
        with EphemeralServerHelper(SelectiveFailHandler) as helper:
            client = SheetsClient(
                webhook_url=helper.url,
                max_retries=2,
                backoff_factor=0.01,
            )
            pl_listing = make_test_listing("wa_ok", country="Poland", city="Warsaw")
            it_listing = make_test_listing("ve_fail", country="Italy", city="Venezia")

            res = client.sync([pl_listing, it_listing])
            self.assertEqual(res["status"], "partial_failure")
            self.assertEqual(res["total_synced"], 1)
            self.assertEqual(res["partitions"]["Poland (Warszawa)"]["status"], "success")
            self.assertEqual(res["partitions"]["Italy (Venezia)"]["status"], "error")

    def test_comprehensive_formula_injection_escaping(self) -> None:
        """Verifies formula injection characters (=, +, -, @) are neutralized across all fields."""
        malicious = make_test_listing("inj_99", country="Poland", city="=CityFormula")
        malicious.title = '=HYPERLINK("http://evil.com", "Malicious")'
        malicious.ai.summary = "@summaryFormula"
        malicious.ai.lease_terms = "-leaseFormula"
        malicious.ai.red_flags = ["+redFlagFormula"]
        malicious.geo.nearest_supermarket_name = "=SupermarketFormula"

        client = SheetsClient()
        serialized = client.serialize_listing(malicious)

        self.assertTrue(serialized["title"].startswith("'"), "Title formula prefix missing")
        self.assertTrue(serialized["city"].startswith("'"), "City formula prefix missing")
        self.assertTrue(serialized["ai_summary"].startswith("'"), "Summary formula prefix missing")
        self.assertTrue(serialized["lease_terms"].startswith("'"), "Lease terms formula prefix missing")
        self.assertTrue(serialized["red_flags"].startswith("'"), "Red flags formula prefix missing")
        self.assertTrue(serialized["supermarket_name"].startswith("'"), "Supermarket formula prefix missing")

    def test_unconfigured_and_invalid_urls_skip_safely(self) -> None:
        """Verifies offline placeholders and invalid schemes skip cleanly without network calls."""
        client_empty = SheetsClient(webhook_url="")
        self.assertEqual(client_empty.sync([make_test_listing()])["status"], "skipped")

        client_placeholder = SheetsClient(
            webhook_url="https://script.google.com/macros/s/YOUR_DEPLOYMENT_ID/exec"
        )
        self.assertEqual(client_placeholder.sync([make_test_listing()])["status"], "skipped")

        client_invalid = SheetsClient(webhook_url="ftp://invalid-scheme.com/webhook")
        self.assertEqual(client_invalid.sync([make_test_listing()])["status"], "skipped")


if __name__ == "__main__":
    unittest.main()
