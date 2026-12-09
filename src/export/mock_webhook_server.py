"""
Mock Webhook Server for RentSearch.
Simulates Google Apps Script Web App execution endpoints, including HTTP 302 redirects,
token verification, custom error responses, and payload history tracking on ephemeral ports.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Dict, List, Optional, Union
from urllib.parse import parse_qs, urlparse

logger = logging.getLogger("rentsearch.export.mock_webhook_server")


class _MockWebhookRequestHandler(BaseHTTPRequestHandler):
    """Internal HTTP request handler simulating Google Apps Script Web App endpoints."""

    def log_message(self, format: str, *args: Any) -> None:
        """Suppress console logging during test runs."""
        pass

    def do_POST(self) -> None:
        server: MockWebhookServer = self.server  # type: ignore

        if server.latency_sec > 0:
            time.sleep(server.latency_sec)

        # Read request body
        try:
            content_length = int(self.headers.get("Content-Length", 0))
            raw_body = self.rfile.read(content_length)
            body_str = raw_body.decode("utf-8") if raw_body else ""
            payload = json.loads(body_str) if body_str else {}
        except Exception as exc:
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(
                json.dumps({"status": "error", "message": f"Malformed JSON: {exc}"}).encode("utf-8")
            )
            return

        # Record incoming request metadata and parsed payload (thread-safe)
        with server.lock:
            server.received_requests.append({
                "method": "POST",
                "path": self.path,
                "headers": dict(self.headers),
                "body": body_str,
            })
            server.received_payloads.append(payload)

        # Handle simulated error status if configured
        if server.error_status is not None:
            self.send_response(server.error_status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            error_resp = {
                "status": "error",
                "message": server.error_message or f"Simulated HTTP {server.error_status} error",
            }
            self.wfile.write(json.dumps(error_resp).encode("utf-8"))
            return

        # Calculate rows added count and resolve target sheet tab safely (handles dict, list, or empty)
        if isinstance(payload, list):
            items = payload
            rows_added = len(items)
            sheet_tab = "All Listings"
            success_body = {
                "status": "success",
                "rows_added": rows_added,
                "sheet_tab": sheet_tab,
            }
        elif isinstance(payload, dict):
            action = str(payload.get("action") or "").lower()
            sheet_tab = payload.get("sheet_tab", "All Listings")
            if action in ("get_users", "pull_users"):
                with server.lock:
                    success_body = {
                        "status": "success",
                        "users": dict(server.users_data),
                        "user_list": list(server.users_records.values()),
                        "count": len(server.users_data),
                    }
            elif sheet_tab == "Users & Access" or action in ("sync_users", "register_user", "update_request_count"):
                raw_items = payload.get("items", [payload] if payload else [])
                items = raw_items if isinstance(raw_items, list) else [raw_items]
                with server.lock:
                    for itm in items:
                        if not isinstance(itm, dict):
                            continue
                        cid = str(itm.get("chat_id") or itm.get("user_id") or "").strip()
                        if not cid:
                            continue
                        if action == "update_request_count":
                            rc = int(itm.get("request_count", 0))
                            if cid in server.users_records:
                                server.users_records[cid]["request_count"] = rc
                            else:
                                server.users_records[cid] = {
                                    "chat_id": cid,
                                    "user_id": cid,
                                    "username": "",
                                    "status": server.users_data.get(cid, "pending"),
                                    "request_count": rc,
                                    "registration_timestamp": "",
                                }
                        else:
                            incoming_stat = str(itm.get("status") or "pending").strip().lower()
                            curr_stat = server.users_data.get(cid)
                            effective_stat = (
                                curr_stat
                                if curr_stat in ("active", "banned") and incoming_stat == "pending"
                                else incoming_stat
                            )
                            server.users_data[cid] = effective_stat
                            server.users_records[cid] = {
                                "chat_id": cid,
                                "user_id": cid,
                                "username": itm.get("username", ""),
                                "status": effective_stat,
                                "request_count": int(itm.get("request_count", 0)),
                                "registration_timestamp": itm.get("registration_timestamp") or itm.get("registered_at", ""),
                            }
                success_body = {
                    "status": "success",
                    "rows_added": len(items),
                    "sheet_tab": "Users & Access",
                }
            else:
                items = payload.get("items")
                if items is not None:
                    rows_added = len(items) if isinstance(items, list) else 1
                else:
                    if any(k in payload for k in ("id", "title", "url", "chat_id", "user_id")):
                        rows_added = 1
                    else:
                        rows_added = 0
                success_body = {
                    "status": "success",
                    "rows_added": rows_added,
                    "sheet_tab": sheet_tab,
                }
        else:
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(
                json.dumps({"status": "error", "message": "Expected JSON object or list"}).encode("utf-8")
            )
            return

        # Google Apps Script Web App 302 Redirect simulation mode
        if server.simulate_redirect:
            token = f"redir_token_{len(server.received_payloads)}_{int(time.time() * 1000)}"
            with server.lock:
                server.pending_responses[token] = success_body

            port = server.server_address[1]
            echo_url = f"http://{server.host}:{port}/macros/echo?token={token}"
            self.send_response(302)
            self.send_header("Location", echo_url)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            try:
                self.wfile.write(b"<html><body>Redirecting to Google Apps Script echo...</body></html>")
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass
            return

        # Direct 200 OK mode
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        try:
            self.wfile.write(json.dumps(success_body).encode("utf-8"))
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass

    def do_GET(self) -> None:
        server: MockWebhookServer = self.server  # type: ignore

        if server.latency_sec > 0:
            time.sleep(server.latency_sec)

        parsed_url = urlparse(self.path)

        # Echo redirect handler (simulates Google Apps Script 302 target)
        if "/macros/echo" in parsed_url.path:
            query = parse_qs(parsed_url.query)
            token = query.get("token", [""])[0]

            with server.lock:
                server.received_requests.append({
                    "method": "GET",
                    "path": self.path,
                    "headers": dict(self.headers),
                    "body": "",
                })
                resp_data = server.pending_responses.pop(
                    token,
                    {"status": "success", "rows_added": 0, "sheet_tab": "All Listings"},
                )

            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            try:
                self.wfile.write(json.dumps(resp_data).encode("utf-8"))
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass
            return

        # Health probe endpoint
        if parsed_url.path in ("/health", "/status"):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            try:
                self.wfile.write(
                    json.dumps({"status": "active", "service": "MockWebhookServer"}).encode("utf-8")
                )
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass
            return

        # Users & Access pull action via GET query params
        query = parse_qs(parsed_url.query)
        action = query.get("action", [""])[0].lower()
        tab = query.get("tab", [""])[0]
        if action in ("get_users", "pull_users") or tab == "Users & Access":
            with server.lock:
                server.received_requests.append({
                    "method": "GET",
                    "path": self.path,
                    "headers": dict(self.headers),
                    "body": "",
                })
                resp_data = {
                    "status": "success",
                    "users": dict(server.users_data),
                    "user_list": list(server.users_records.values()),
                    "count": len(server.users_data),
                }
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            try:
                self.wfile.write(json.dumps(resp_data).encode("utf-8"))
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass
            return

        self.send_response(404)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        try:
            self.wfile.write(json.dumps({"status": "error", "message": "Not Found"}).encode("utf-8"))
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass


class MockWebhookServer(HTTPServer):
    """
    Lightweight, thread-safe mock HTTP server simulating Google Apps Script Web App.
    Runs on localhost ephemeral port 0 (127.0.0.1:0) for hermetic, zero-external-dependency testing.
    """

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 0,
        simulate_redirect: bool = False,
        error_status: Optional[int] = None,
        error_message: Optional[str] = None,
        latency_sec: float = 0.0,
    ) -> None:
        self.host = host
        self.simulate_redirect = simulate_redirect
        self.error_status = error_status
        self.error_message = error_message
        self.latency_sec = latency_sec

        self.lock = threading.Lock()
        self.received_payloads: List[Dict[str, Any]] = []
        self.received_requests: List[Dict[str, Any]] = []
        self.pending_responses: Dict[str, Dict[str, Any]] = {}
        self.users_data: Dict[str, str] = {}
        self.users_records: Dict[str, Dict[str, Any]] = {}

        self._thread: Optional[threading.Thread] = None
        self._is_running = False

        self.allow_reuse_address = True
        super().__init__((host, port), _MockWebhookRequestHandler)

    @property
    def assigned_port(self) -> int:
        """The dynamically bound OS ephemeral port."""
        return self.server_address[1]

    @property
    def url(self) -> str:
        """Fully-qualified webhook URL simulating Google Apps Script exec endpoint."""
        return f"http://{self.host}:{self.assigned_port}/macros/s/mock-webhook/exec"

    def clear(self) -> None:
        """Resets all recorded payloads and requests."""
        with self.lock:
            self.received_payloads.clear()
            self.received_requests.clear()
            self.pending_responses.clear()
            self.users_data.clear()
            self.users_records.clear()

    def simulate_admin_set_status(self, chat_id: str, status: str, username: str = "") -> None:
        """Simulate an administrator setting user status directly in Google Sheets."""
        with self.lock:
            cid = str(chat_id)
            stat = str(status).strip().lower()
            self.users_data[cid] = stat
            if cid in self.users_records:
                self.users_records[cid]["status"] = stat
                if username:
                    self.users_records[cid]["username"] = username
            else:
                self.users_records[cid] = {
                    "chat_id": cid,
                    "user_id": cid,
                    "username": username,
                    "status": stat,
                    "request_count": 0,
                    "registration_timestamp": "",
                }

    def start(self) -> MockWebhookServer:
        """Starts the server in a background daemon thread."""
        if not self._is_running:
            self._is_running = True
            self._thread = threading.Thread(
                target=self.serve_forever,
                name=f"MockWebhookServer-{self.assigned_port}",
                daemon=True,
            )
            self._thread.start()
        return self

    def stop(self) -> None:
        """Gracefully shuts down the server and closes the underlying socket."""
        if self._is_running:
            self._is_running = False
            try:
                self.shutdown()
            except Exception:
                pass
            try:
                self.server_close()
            except Exception:
                pass
            if self._thread and self._thread.is_alive():
                self._thread.join(timeout=2.0)

    def __enter__(self) -> MockWebhookServer:
        return self.start()

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.stop()
