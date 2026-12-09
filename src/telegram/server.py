"""
Lightweight Static Web Server for Telegram Mini App.
Serves settings.html and index.html locally or for tunneling to Telegram WebApp,
with an autonomous HTTP /health endpoint for 24/7 cloud container monitoring.
"""

from __future__ import annotations

import functools
import http.server
import json
import logging
import os
import socket
import socketserver
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import parse_qs, urlparse

logger = logging.getLogger("rentsearch.telegram.server")

DEFAULT_PORT = 8080
FALLBACK_PORTS = [8081, 8082, 8088, 8888, 8899]
WEBAPP_DIR = Path(__file__).resolve().parent / "webapp"
MAX_POST_BODY_BYTES = 65536


class MiniAppHandler(http.server.SimpleHTTPRequestHandler):
    """HTTP request handler serving files from src/telegram/webapp directory, /health probe, and MiniApp JSON API."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(WEBAPP_DIR), **kwargs)

    def _is_health_path(self) -> bool:
        """Returns True if the requested URL path targets the /health endpoint."""
        return self.path == "/health" or self.path.startswith("/health?")

    def _send_json(self, status_code: int, data: Dict[str, Any]) -> None:
        payload = json.dumps(data, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _handle_api_get(self) -> bool:
        parsed = urlparse(self.path)
        route = parsed.path.rstrip("/")
        qs = parse_qs(parsed.query)

        if route == "/api/preferences":
            try:
                from src.config.user_preferences import PreferencesManager
                chat_id = (qs.get("chat_id", [None])[0] or os.getenv("TELEGRAM_CHAT_ID") or "741845719").strip()
                mgr = PreferencesManager()
                prefs = mgr.get_user_preferences(chat_id)
                self._send_json(200, {"status": "ok", "preferences": prefs.model_dump()})
            except Exception as e:
                self._send_json(500, {"status": "error", "error": str(e)})
            return True

        if route in ("/api/listings", "/api/listing"):
            try:
                from src.storage.listing_db import ListingDatabase
                db_path = os.getenv("RENTSEARCH_DB_PATH") or "data/rentsearch.db"
                db = ListingDatabase(db_path=db_path)
                try:
                    target_id = qs.get("id", [None])[0]
                    if target_id:
                        item = db.get_listing(target_id.strip())
                        self._send_json(200, {"status": "ok", "listing": item})
                        return True

                    city = qs.get("city", [None])[0]
                    deal_type = qs.get("deal_type", [None])[0]
                    property_type = qs.get("property_type", [None])[0]
                    max_price_raw = qs.get("max_price", [None])[0]
                    max_price = float(max_price_raw) if max_price_raw else None
                    limit_raw = qs.get("limit", ["25"])[0]
                    limit = max(1, min(100, int(limit_raw)))

                    chat_id = (qs.get("chat_id", [None])[0] or "").strip()
                    include_decided = qs.get("include_decided", ["0"])[0] == "1"
                    excluded_ids = set()
                    if chat_id and not include_decided:
                        dec_rows = db._conn.execute(
                            "SELECT composite_id FROM user_decisions WHERE chat_id = ? AND state IN ('wishlist', 'archived')",
                            (chat_id,),
                        ).fetchall()
                        excluded_ids = {str(dr[0]) for dr in dec_rows}

                    rows = db.search_listings(
                        city=city,
                        deal_type=deal_type,
                        property_type=property_type,
                        max_price=max_price,
                        limit=limit,
                    )
                    from src.models.listing import detect_scam_warnings
                    items = []
                    for r in rows:
                        d = dict(r)
                        if excluded_ids and str(d.get("composite_id") or "") in excluded_ids:
                            continue
                        if d.get("photos_json"):
                            try:
                                d["photos"] = json.loads(d["photos_json"])
                            except Exception:
                                d["photos"] = []
                        else:
                            d["photos"] = []
                        d["scam_warnings"] = detect_scam_warnings(d)
                        items.append(d)
                    self._send_json(200, {"status": "ok", "count": len(items), "listings": items})
                finally:
                    db.close()
            except Exception as e:
                self._send_json(500, {"status": "error", "error": str(e)})
            return True

        if route == "/api/wishlist":
            try:
                from src.storage.listing_db import ListingDatabase
                chat_id = (qs.get("chat_id", [None])[0] or os.getenv("TELEGRAM_CHAT_ID") or "741845719").strip()
                db_path = os.getenv("RENTSEARCH_DB_PATH") or "data/rentsearch.db"
                db = ListingDatabase(db_path=db_path)
                try:
                    items = db.get_wishlist(chat_id=chat_id, limit=50)
                    self._send_json(200, {"status": "ok", "count": len(items), "listings": items})
                finally:
                    db.close()
            except Exception as e:
                self._send_json(500, {"status": "error", "error": str(e)})
            return True

        if route == "/api/admin/users":
            try:
                req_cid = (qs.get("chat_id", [None])[0] or "").strip()
                admin_cid = (os.getenv("ADMIN_CHAT_ID") or os.getenv("TELEGRAM_CHAT_ID") or "741845719").strip()
                if not req_cid or req_cid != admin_cid:
                    self._send_json(403, {"status": "error", "error": "Forbidden: admin only"})
                    return True
                from src.storage.listing_db import ListingDatabase
                db_path = os.getenv("RENTSEARCH_DB_PATH") or "data/rentsearch.db"
                db = ListingDatabase(db_path=db_path)
                try:
                    users = db.get_all_users()
                    self._send_json(200, {"status": "ok", "count": len(users), "users": users})
                finally:
                    db.close()
            except Exception as e:
                self._send_json(500, {"status": "error", "error": str(e)})
            return True

        return False

    def do_GET(self):
        """Serves static files, /api/* endpoints, or handles the /health endpoint with 200 OK JSON status."""
        if self._is_health_path():
            payload = json.dumps({
                "status": "ok",
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "service": "rentsearch",
                "version": "1.0.0",
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        elif self.path.startswith("/api/"):
            if not self._handle_api_get():
                self._send_json(404, {"status": "error", "error": "Not Found"})
        else:
            super().do_GET()

    def do_HEAD(self):
        """Responds to HEAD requests on /health with 200 OK headers or delegates."""
        if self._is_health_path():
            payload = json.dumps({
                "status": "ok",
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "service": "rentsearch",
                "version": "1.0.0",
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
        else:
            super().do_HEAD()

    def do_POST(self):
        """Rejects POST to /health with HTTP 405 Method Not Allowed; handles POST /api/preferences."""
        if self._is_health_path():
            body = b'{"error": "Method Not Allowed"}'
            self.send_response(405)
            self.send_header("Allow", "GET, HEAD")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        parsed = urlparse(self.path)
        route = parsed.path.rstrip("/")
        if route == "/api/preferences":
            try:
                content_len = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                content_len = 0
            if content_len <= 0 or content_len > MAX_POST_BODY_BYTES:
                self._send_json(413 if content_len > MAX_POST_BODY_BYTES else 400, {
                    "status": "error",
                    "error": "Payload size invalid or exceeds 64KB limit",
                })
                return
            try:
                raw_body = self.rfile.read(content_len).decode("utf-8")
                data = json.loads(raw_body)
                if not isinstance(data, dict):
                    raise ValueError("JSON body must be an object")

                from src.config.user_preferences import PreferencesManager
                chat_id = str(data.get("chat_id") or os.getenv("TELEGRAM_CHAT_ID") or "741845719").strip()
                mgr = PreferencesManager()
                prefs = mgr.get_user_preferences(chat_id)

                if "city" in data and data["city"] is not None:
                    prefs.city = str(data["city"]).lower()
                if "deal_type" in data and data["deal_type"] is not None:
                    prefs.deal_type = str(data["deal_type"]).lower()
                if "property_type" in data and data["property_type"] is not None:
                    prefs.property_type = str(data["property_type"]).lower()
                if "min_price" in data:
                    prefs.min_price = float(data["min_price"]) if data["min_price"] is not None else None
                if "max_price" in data:
                    prefs.max_price = float(data["max_price"]) if data["max_price"] is not None else None
                if "currency" in data and data["currency"] is not None:
                    prefs.currency = str(data["currency"])
                if "max_commute_min" in data and data["max_commute_min"] is not None:
                    prefs.max_commute_min = float(data["max_commute_min"])
                if "max_supermarket_walk_min" in data and data["max_supermarket_walk_min"] is not None:
                    prefs.max_supermarket_walk_min = float(data["max_supermarket_walk_min"])
                if "pets_required" in data and data["pets_required"] is not None:
                    prefs.pets_required = bool(data["pets_required"])
                if "schedule_interval_hours" in data and data["schedule_interval_hours"] is not None:
                    prefs.schedule_interval_hours = int(data["schedule_interval_hours"])
                if "tenant_name" in data and data["tenant_name"] is not None:
                    prefs.tenant_name = str(data["tenant_name"])[:80]
                if "people_count" in data and data["people_count"] is not None:
                    prefs.people_count = max(1, min(20, int(data["people_count"])))
                if "move_in_date" in data and data["move_in_date"] is not None:
                    prefs.move_in_date = str(data["move_in_date"])[:100]
                if "boundary_polygon" in data:
                    poly = data["boundary_polygon"]
                    if isinstance(poly, list) and len(poly) >= 3:
                        prefs.boundary_polygon = [
                            [float(pt[0]), float(pt[1])]
                            for pt in poly[:200]
                            if isinstance(pt, (list, tuple)) and len(pt) >= 2
                        ]
                    else:
                        prefs.boundary_polygon = None

                prefs.is_onboarded = True
                mgr.save_user_preferences(prefs)
                self._send_json(200, {"status": "ok", "preferences": prefs.model_dump()})
            except Exception as e:
                self._send_json(400, {"status": "error", "error": str(e)})
            return

        if route in ("/api/decisions", "/api/admin/status"):
            try:
                content_len = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                content_len = 0
            if content_len <= 0 or content_len > MAX_POST_BODY_BYTES:
                self._send_json(413 if content_len > MAX_POST_BODY_BYTES else 400, {
                    "status": "error",
                    "error": "Payload size invalid or exceeds 64KB limit",
                })
                return
            try:
                raw_body = self.rfile.read(content_len).decode("utf-8")
                data = json.loads(raw_body)
                if not isinstance(data, dict):
                    raise ValueError("JSON body must be an object")

                from src.storage.listing_db import ListingDatabase
                db_path = os.getenv("RENTSEARCH_DB_PATH") or "data/rentsearch.db"
                db = ListingDatabase(db_path=db_path)
                try:
                    if route == "/api/decisions":
                        chat_id = str(data.get("chat_id") or os.getenv("TELEGRAM_CHAT_ID") or "741845719").strip()
                        listing_id = str(data.get("listing_id") or "").strip()
                        state = str(data.get("state") or "wishlist").strip().lower()
                        notes = data.get("notes")
                        if not listing_id:
                            raise ValueError("listing_id is required")
                        ok = db.set_decision(listing_id, chat_id, state, notes=notes)
                        self._send_json(200, {"status": "ok", "updated": ok, "listing_id": listing_id, "state": state})
                        return

                    admin_cid = (os.getenv("ADMIN_CHAT_ID") or os.getenv("TELEGRAM_CHAT_ID") or "741845719").strip()
                    caller_cid = str(data.get("admin_chat_id") or data.get("chat_id") or "").strip()
                    if not caller_cid or caller_cid != admin_cid:
                        self._send_json(403, {"status": "error", "error": "Forbidden: admin only"})
                        return
                    target_cid = str(data.get("target_chat_id") or "").strip()
                    new_status = str(data.get("status") or "").strip().lower()
                    if not target_cid or new_status not in ("pending", "active", "banned"):
                        raise ValueError("Valid target_chat_id and status required")
                    db.set_user_status(target_cid, new_status)
                    self._send_json(200, {"status": "ok", "target_chat_id": target_cid, "new_status": new_status})
                finally:
                    db.close()
            except Exception as e:
                self._send_json(400, {"status": "error", "error": str(e)})
            return

        self.send_error(501, "Unsupported method (%r)" % self.command)

    def do_PUT(self):
        """Rejects PUT to /health with HTTP 405 Method Not Allowed."""
        if self._is_health_path():
            body = b'{"error": "Method Not Allowed"}'
            self.send_response(405)
            self.send_header("Allow", "GET, HEAD")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_error(501, "Unsupported method (%r)" % self.command)

    def do_DELETE(self):
        """Rejects DELETE to /health with HTTP 405 Method Not Allowed."""
        if self._is_health_path():
            body = b'{"error": "Method Not Allowed"}'
            self.send_response(405)
            self.send_header("Allow", "GET, HEAD")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_error(501, "Unsupported method (%r)" % self.command)

    def do_OPTIONS(self):
        """Respond to CORS preflight requests with 204 No Content."""
        self.send_response(204)
        self.send_header("Access-Control-Allow-Methods", "GET, HEAD, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def end_headers(self):
        # Enable CORS, security headers, and disable caching for seamless Telegram Mini App reloading
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        super().end_headers()

    def log_message(self, format, *args):
        logger.debug("[MiniApp Server] %s", format % args)


class ThreadedTCPServer(socketserver.ThreadingTCPServer):
    """Multi-threaded TCP server supporting concurrent requests and cross-platform port exclusivity."""
    daemon_threads = True
    allow_reuse_address = (os.name != "nt")

    def server_bind(self):
        if os.name == "nt":
            try:
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            except OSError:
                pass
        super().server_bind()


class MiniAppServer:
    """Manages the background HTTP server for the Telegram Mini App."""

    def __init__(self, port: int = DEFAULT_PORT, auto_fallback: bool = True, host: Optional[str] = None) -> None:
        self.port = port
        self.auto_fallback = auto_fallback
        self.host = host
        self._lock = threading.Lock()
        self._server: Optional[socketserver.ThreadingTCPServer] = None
        self._thread: Optional[threading.Thread] = None

    def start(self) -> str:
        """Starts the server in a daemon thread and returns the display URL."""
        with self._lock:
            if self._server is not None:
                return f"http://127.0.0.1:{self.port}"

            bind_host = self.host or os.getenv("HOST", "0.0.0.0")

            server: Optional[socketserver.ThreadingTCPServer] = None
            ports_to_try = [self.port]
            if self.auto_fallback:
                for p in FALLBACK_PORTS:
                    if p not in ports_to_try:
                        ports_to_try.append(p)
                if 0 not in ports_to_try:
                    ports_to_try.append(0)

            last_error: Optional[Exception] = None
            for candidate_port in ports_to_try:
                try:
                    server = ThreadedTCPServer((bind_host, candidate_port), MiniAppHandler)
                    break
                except OSError as err:
                    last_error = err
                    if not self.auto_fallback:
                        raise
                    logger.warning(
                        "Port %d unavailable (%s), trying next fallback...",
                        candidate_port,
                        err,
                    )

            if server is None:
                if last_error:
                    raise last_error
                raise RuntimeError("Failed to bind MiniAppServer to any port.")

            self._server = server
            self.port = self._server.server_address[1]
            self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
            self._thread.start()
            url = f"http://127.0.0.1:{self.port}"
            logger.info("MiniApp local server running at %s (bound to %s:%d, serving %s)", url, bind_host, self.port, WEBAPP_DIR)
            return url

    def stop(self) -> None:
        """Stops the server gracefully."""
        with self._lock:
            srv, self._server = self._server, None
            t, self._thread = self._thread, None
        if srv:
            srv.shutdown()
            srv.server_close()
        if t:
            t.join(timeout=2.0)
        logger.info("MiniApp local server stopped.")


if __name__ == "__main__":
    import time
    server = MiniAppServer(port=8080)
    url = server.start()
    print(f"Server started at {url}. Press Ctrl+C to stop.")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        server.stop()
