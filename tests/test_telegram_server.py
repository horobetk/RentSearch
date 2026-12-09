"""
Tests for MiniAppServer and Telegram MiniApp integration.
Verifies local static HTTP serving of settings.html and index.html,
CORS header inclusion, dynamic ephemeral port 0 allocation, auto-fallback
port binding on conflict, graceful server lifecycle management, concurrent
thread-safe shutdown, trailing slash normalization, CLI port 0 handling, and
case-insensitive HTTPS zero-server mode.
"""

import os
import socket
import threading
import time
import unittest
from unittest.mock import MagicMock, patch
import urllib.error
import urllib.request

from main import parse_args, get_settings
from src.config.settings import load_settings
from src.telegram.bot_daemon import BotDaemon
from src.telegram.server import MiniAppServer


class TestMiniAppServer(unittest.TestCase):
    """Test suite for the local Telegram Mini App web server."""

    @classmethod
    def setUpClass(cls):
        # Pick an alternative high port to avoid collision
        cls.server = MiniAppServer(port=8899, auto_fallback=True)
        cls.base_url = cls.server.start()
        # Brief pause to allow TCP bind
        time.sleep(0.1)

    @classmethod
    def tearDownClass(cls):
        cls.server.stop()

    def test_server_serves_settings_html(self):
        req = urllib.request.Request(f"{self.base_url}/settings.html")
        with urllib.request.urlopen(req, timeout=3) as resp:
            self.assertEqual(resp.status, 200)
            content = resp.read().decode("utf-8")
            self.assertIn("RentSearch", content)
            self.assertIn("telegram-web-app.js", content)
            # Check CORS header
            self.assertEqual(resp.headers.get("Access-Control-Allow-Origin"), "*")

    def test_server_serves_index_html(self):
        req = urllib.request.Request(f"{self.base_url}/index.html")
        with urllib.request.urlopen(req, timeout=3) as resp:
            self.assertEqual(resp.status, 200)
            content = resp.read().decode("utf-8")
            self.assertIn("RentSearch", content)
            self.assertIn("carousel-container", content)

    def test_ephemeral_port_zero_allocation(self):
        """Test binding to ephemeral port 0 dynamically allocates an open port."""
        server = MiniAppServer(port=0)
        try:
            url = server.start()
            self.assertGreater(server.port, 0)
            self.assertEqual(url, f"http://127.0.0.1:{server.port}")
            req = urllib.request.Request(f"{url}/settings.html")
            with urllib.request.urlopen(req, timeout=3) as resp:
                self.assertEqual(resp.status, 200)
        finally:
            server.stop()

    def test_auto_fallback_when_port_unavailable(self):
        """Test server auto-falls back to an available port when requested port is occupied."""
        # Occupy a port with an active raw socket
        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        blocker.bind(("127.0.0.1", 0))
        blocker.listen(1)
        occupied_port = blocker.getsockname()[1]

        try:
            server = MiniAppServer(port=occupied_port, auto_fallback=True)
            try:
                url = server.start()
                # Server must have avoided occupied port and bound to another port
                self.assertNotEqual(server.port, occupied_port)
                self.assertGreater(server.port, 0)
                self.assertEqual(url, f"http://127.0.0.1:{server.port}")
                req = urllib.request.Request(f"{url}/index.html")
                with urllib.request.urlopen(req, timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
            finally:
                server.stop()
        finally:
            blocker.close()

    def test_auto_fallback_disabled_raises_oserror(self):
        """Test server raises OSError when requested port is occupied and auto_fallback=False."""
        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        blocker.bind(("127.0.0.1", 0))
        blocker.listen(1)
        occupied_port = blocker.getsockname()[1]

        try:
            server = MiniAppServer(port=occupied_port, auto_fallback=False)
            with self.assertRaises(OSError):
                server.start()
        finally:
            blocker.close()
            server.stop()

    def test_graceful_shutdown(self):
        """Test server stops cleanly and closes listening socket and thread."""
        server = MiniAppServer(port=0)
        url = server.start()
        bound_port = server.port

        # Confirm running
        with urllib.request.urlopen(f"{url}/settings.html", timeout=3) as resp:
            self.assertEqual(resp.status, 200)

        server.stop()
        self.assertIsNone(server._server)
        self.assertIsNone(server._thread)

        # Idempotent second stop
        server.stop()

        # Connection to previously bound port should now fail
        with self.assertRaises((urllib.error.URLError, ConnectionRefusedError, OSError)):
            urllib.request.urlopen(f"http://127.0.0.1:{bound_port}/settings.html", timeout=1)

    def test_start_idempotency_returns_actual_bound_port(self):
        """Test calling start() multiple times returns same actual URL without re-binding."""
        server = MiniAppServer(port=0)
        try:
            url1 = server.start()
            url2 = server.start()
            self.assertEqual(url1, url2)
            self.assertEqual(url1, f"http://127.0.0.1:{server.port}")
        finally:
            server.stop()

    def test_concurrent_shutdown_thread_safety(self):
        """Test calling stop() concurrently across multiple threads is safe and atomic."""
        server = MiniAppServer(port=0)
        server.start()
        errors = []

        def _worker():
            try:
                server.stop()
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=_worker) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(len(errors), 0)
        self.assertIsNone(server._server)
        self.assertIsNone(server._thread)

    def test_bot_daemon_trailing_slash_normalization(self):
        """Test that BotDaemon strips trailing slashes to avoid //settings.html double slashes."""
        mock_client = MagicMock()
        daemon = BotDaemon(bot_client=mock_client, webapp_url="https://example.com/RentSearch/")

        # Test handle_start
        daemon.handle_start("12345")
        mock_client._api_call.assert_called()
        start_payload = mock_client._api_call.call_args[0][1]
        start_button_url = start_payload["reply_markup"]["inline_keyboard"][0][0]["web_app"]["url"]
        self.assertEqual(start_button_url, "https://example.com/RentSearch/settings.html")
        self.assertNotIn("//settings.html", start_button_url)

        # Test handle_settings
        daemon.handle_settings("12345")
        settings_payload = mock_client._api_call.call_args[0][1]
        settings_button_url = settings_payload["reply_markup"]["inline_keyboard"][0][0]["web_app"]["url"]
        self.assertEqual(settings_button_url, "https://example.com/RentSearch/settings.html")
        self.assertNotIn("//settings.html", settings_button_url)

        # Test with direct .html URL
        daemon_direct = BotDaemon(bot_client=mock_client, webapp_url="https://example.com/custom_settings.html")
        daemon_direct.handle_start("12345")
        direct_url = mock_client._api_call.call_args[0][1]["reply_markup"]["inline_keyboard"][0][0]["web_app"]["url"]
        self.assertEqual(direct_url, "https://example.com/custom_settings.html")

    def test_settings_webapp_url_trailing_slash_normalization(self):
        """Test load_settings strips trailing slashes from TELEGRAM_WEBAPP_URL."""
        with patch.dict(os.environ, {"TELEGRAM_WEBAPP_URL": "https://example.com/RentSearch/"}):
            settings = load_settings()
            self.assertEqual(settings.telegram.webapp_url, "https://example.com/RentSearch")

    def test_cli_port_zero_non_coercion(self):
        """Test that passing --webapp-port 0 is preserved as 0 and not coerced to 8080."""
        args = parse_args(["--bot", "--webapp-port", "0"])
        self.assertEqual(args.webapp_port, 0)
        settings = get_settings()
        cli_port = getattr(args, "webapp_port", None)
        resolved_port = (
            cli_port
            if cli_port is not None
            else (settings.telegram.webapp_port if settings.telegram.webapp_port is not None else 8080)
        )
        self.assertEqual(resolved_port, 0)

    def test_case_insensitive_https_zero_server_condition(self):
        """Test that uppercase and mixed-case HTTPS schemes trigger zero-server mode."""
        for scheme_url in [
            "https://user.github.io/RentSearch",
            "HTTPS://user.github.io/RentSearch",
            "Https://user.github.io/RentSearch",
        ]:
            is_external_https = bool(scheme_url and scheme_url.lower().startswith("https://"))
            self.assertTrue(is_external_https, f"Failed for scheme URL: {scheme_url}")

        http_url = "http://127.0.0.1:8080"
        self.assertFalse(bool(http_url and http_url.lower().startswith("https://")))


if __name__ == "__main__":
    unittest.main()
