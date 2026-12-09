"""
Adversarial Stress Test Suite for RentSearch Milestone 5 (tests/test_challenger_m5_2.py).
Conducted by Challenger M5.2.

Stress-Testing Vectors:
1. Corrupted Deduplication Store Recovery:
   - Truncated binary, trailing comma, syntax error, primitive root, 0-byte file.
   - Assert pipeline does not crash (exit code 0), quarantine backup is created, clean store initialized.
2. Webhook Fault Injection:
   - Server errors (500, 502, 503, 504) -> verify exponential backoff retries & graceful non-fatal reporting.
   - Client errors (400, 401, 403, 404) -> verify fast fail on attempt 1 without retry hanging.
   - Dead/unreachable port (ConnectionRefused) -> verify non-fatal error handling.
   - Application-level error payload (HTTP 200 with error status).
3. Pathological File Paths on Windows:
   - Directories with spaces, Unicode/diacritics (Polish 'żółw', Italian 'città'), and deep missing parent hierarchies.
4. Concurrent Subprocess Execution:
   - Multiple concurrent pipeline invocations on isolated and shared directories.
"""

from __future__ import annotations

import concurrent.futures
import csv
import json
import logging
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
from threading import Thread
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PYTHON_EXE = sys.executable
MAIN_SCRIPT = PROJECT_ROOT / "main.py"


def get_free_port() -> int:
    """Finds an unused ephemeral port by binding and immediately closing."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def run_pipeline(
    args: List[str],
    env_overrides: Optional[Dict[str, str]] = None,
    cwd: Optional[Path] = None,
    timeout: float = 60.0,
) -> subprocess.CompletedProcess:
    """Executes main.py CLI pipeline in a controlled subprocess with hermetic environment."""
    env = os.environ.copy()
    env["PYTHONPATH"] = str(PROJECT_ROOT)
    env["MOCK_AI"] = "true"
    env["RENTSEARCH_MOCK_GEO"] = "true"
    if env_overrides:
        env.update(env_overrides)

    cmd = [PYTHON_EXE, str(MAIN_SCRIPT)] + args
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        env=env,
        cwd=str(cwd or PROJECT_ROOT),
        timeout=timeout,
    )


class BaseChallengerTestCase(unittest.TestCase):
    """Base test case providing isolated temporary storage directories and environment overrides."""

    def setUp(self) -> None:
        self.test_dir = tempfile.TemporaryDirectory()
        self.temp_path = Path(self.test_dir.name).resolve()

        self.seen_path = self.temp_path / "seen_listings.json"
        self.csv_path = self.temp_path / "results.csv"
        self.json_path = self.temp_path / "results.json"
        self.cache_path = self.temp_path / "spatial_cache.db"

        self.env_overrides = {
            "SEEN_LISTINGS_PATH": str(self.seen_path),
            "RESULTS_CSV_PATH": str(self.csv_path),
            "RESULTS_JSON_PATH": str(self.json_path),
            "SPATIAL_CACHE_PATH": str(self.cache_path),
            "RENTSEARCH_DATA_DIR": str(self.temp_path),
            "MOCK_AI": "true",
            "RENTSEARCH_MOCK_GEO": "true",
        }

        self.common_path_args = [
            "--seen-path", str(self.seen_path),
            "--csv-path", str(self.csv_path),
            "--json-path", str(self.json_path),
        ]

    def tearDown(self) -> None:
        try:
            self.test_dir.cleanup()
        except OSError:
            pass

    def get_run_args(self, extra_args: List[str]) -> List[str]:
        return self.common_path_args + extra_args


# ==============================================================================
# VECTOR 1: CORRUPTED DEDUPLICATION STORE RECOVERY
# ==============================================================================
class TestCorruptedDeduplicationRecovery(BaseChallengerTestCase):
    """Stress-tests pipeline resilience against various corruptions of seen_listings.json."""

    def test_corrupt_trailing_comma(self) -> None:
        """Trailing comma syntax error is quarantined and store reinitialized with 6 listings."""
        self.seen_path.write_text('{"version": "1.0", "listings": {"a": 1,}}', encoding="utf-8")

        res = run_pipeline(self.get_run_args(["--sample", "--mock-ai"]), env_overrides=self.env_overrides)
        self.assertEqual(res.returncode, 0, f"Pipeline crashed on trailing comma: {res.stderr}")

        # Check quarantine file exists
        backups = list(self.temp_path.glob("seen_listings.corrupt.*"))
        self.assertGreaterEqual(len(backups), 1, "Quarantine file was not created for trailing comma")

        # Verify seen store was rewritten with 6 records
        with open(self.seen_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(len(data.get("listings", data)), 6)
        self.assertTrue(self.csv_path.exists())

    def test_corrupt_binary_truncated_junk(self) -> None:
        """Arbitrary non-UTF8 binary junk is quarantined and store recovers cleanly."""
        self.seen_path.write_bytes(b"\x00\xff\xfe\xca\xfe\xba\xbe\x00\x01\x02\x03\x80\x99")

        res = run_pipeline(self.get_run_args(["--sample", "--mock-ai"]), env_overrides=self.env_overrides)
        self.assertEqual(res.returncode, 0, f"Pipeline crashed on binary junk: {res.stderr}")

        backups = list(self.temp_path.glob("seen_listings.corrupt.*"))
        self.assertGreaterEqual(len(backups), 1, "Quarantine file was not created for binary junk")

        with open(self.seen_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(len(data.get("listings", data)), 6)

    def test_corrupt_half_written_truncated_json(self) -> None:
        """Abruptly truncated JSON simulates crash during write: quarantine & recover."""
        self.seen_path.write_text('{"version": "1.0", "listings": {"otodom:101": {"title": "Ap', encoding="utf-8")

        res = run_pipeline(self.get_run_args(["--sample", "--mock-ai"]), env_overrides=self.env_overrides)
        self.assertEqual(res.returncode, 0, f"Pipeline crashed on truncated JSON: {res.stderr}")

        backups = list(self.temp_path.glob("seen_listings.corrupt.*"))
        self.assertGreaterEqual(len(backups), 1, "Quarantine file was not created for truncated JSON")

        with open(self.seen_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(len(data.get("listings", data)), 6)

    def test_corrupt_primitive_root_types(self) -> None:
        """JSON with primitive root types (e.g. integer 42 or string) quarantined and reinitialized."""
        # Primitive integer
        self.seen_path.write_text("42", encoding="utf-8")

        res = run_pipeline(self.get_run_args(["--sample", "--mock-ai"]), env_overrides=self.env_overrides)
        self.assertEqual(res.returncode, 0, f"Pipeline crashed on primitive int: {res.stderr}")

        backups = list(self.temp_path.glob("seen_listings.corrupt.*"))
        self.assertGreaterEqual(len(backups), 1, "Quarantine file was not created for primitive root")

        with open(self.seen_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(len(data.get("listings", data)), 6)

    def test_corrupt_empty_zero_byte_file(self) -> None:
        """Completely empty (0 byte) file quarantined and reinitialized."""
        self.seen_path.write_bytes(b"")

        res = run_pipeline(self.get_run_args(["--sample", "--mock-ai"]), env_overrides=self.env_overrides)
        self.assertEqual(res.returncode, 0, f"Pipeline crashed on empty 0-byte file: {res.stderr}")

        backups = list(self.temp_path.glob("seen_listings.corrupt.*"))
        self.assertGreaterEqual(len(backups), 1, "Quarantine file was not created for 0-byte file")

        with open(self.seen_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(len(data.get("listings", data)), 6)


# ==============================================================================
# VECTOR 2: WEBHOOK FAULT INJECTION & RESILIENCE
# ==============================================================================
class FaultInjectingServer(HTTPServer):
    """Custom HTTPServer tracking requests and timestamps for fault injection verification."""

    def __init__(self, server_address, RequestHandlerClass):
        super().__init__(server_address, RequestHandlerClass)
        self.request_records: List[Dict[str, Any]] = []
        self.configured_status: int = 500
        self.configured_payload: bytes = b'{"status": "error", "message": "Fault injection"}'
        self.redirect_to: Optional[str] = None


class FaultHandler(BaseHTTPRequestHandler):
    """HTTP handler with programmable response codes and request logging."""

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length) if length > 0 else b""
        server: FaultInjectingServer = self.server  # type: ignore

        server.request_records.append({
            "path": self.path,
            "headers": dict(self.headers),
            "body": body,
            "timestamp": time.time(),
        })

        if server.redirect_to:
            self.send_response(302)
            self.send_header("Location", server.redirect_to)
            self.end_headers()
            return

        self.send_response(server.configured_status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(server.configured_payload)

    def log_message(self, format: str, *args: Any) -> None:
        # Suppress standard logging during tests
        pass


class TestWebhookFaultInjection(BaseChallengerTestCase):
    """Stress-tests Google Sheets webhook client against network and server faults."""

    def _start_server(self, status: int = 500, payload: bytes = b'{"status": "error"}') -> Tuple[FaultInjectingServer, Thread, str]:
        server = FaultInjectingServer(("127.0.0.1", 0), FaultHandler)
        server.configured_status = status
        server.configured_payload = payload
        port = server.server_address[1]
        url = f"http://127.0.0.1:{port}/macros/s/test/exec"

        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server, thread, url

    def test_webhook_retriable_500_retries_and_exponential_backoff(self) -> None:
        """HTTP 500 triggers exactly 3 attempts with exponential backoff; pipeline finishes gracefully."""
        server, thread, url = self._start_server(status=500, payload=b'{"status": "error", "error": "Internal 500"}')
        try:
            # Run for Warsaw city only (1 partition) to measure precise backoff delays
            args = self.get_run_args(["--sample", "--mock-ai", "--city", "warsaw", "--sync-sheets", "--sheets-url", url])
            t0 = time.time()
            res = run_pipeline(args, env_overrides=self.env_overrides, timeout=30.0)
            elapsed = time.time() - t0

            # 1. Pipeline should not crash (exit code 0)
            self.assertEqual(res.returncode, 0, f"Pipeline crashed on HTTP 500: {res.stderr}")

            # 2. Server must have recorded exactly 3 attempts (max_retries = 3)
            attempts = len(server.request_records)
            self.assertEqual(attempts, 3, f"Expected 3 retry attempts on HTTP 500, got {attempts}")

            # 3. Verify exponential backoff: delay1 ~ 1.0s, delay2 ~ 2.0s => total elapsed >= 3.0s
            t_reqs = [rec["timestamp"] for rec in server.request_records]
            delta1 = t_reqs[1] - t_reqs[0]
            delta2 = t_reqs[2] - t_reqs[1]
            self.assertGreaterEqual(delta1, 0.8, f"Attempt 2 occurred too fast ({delta1:.2f}s < 0.8s)")
            self.assertGreaterEqual(delta2, 1.8, f"Attempt 3 occurred too fast ({delta2:.2f}s < 1.8s)")
            self.assertGreaterEqual(elapsed, 3.0, f"Total elapsed time too short ({elapsed:.2f}s < 3.0s)")

            # 4. Logs/summary table must report Sheets sync failure gracefully
            self.assertIn("ERROR", (res.stdout + res.stderr).upper())
        finally:
            server.shutdown()
            server.server_close()

    def test_webhook_retriable_502_503_504_retries(self) -> None:
        """HTTP 502, 503, 504 are recognized as retriable server errors."""
        for error_code in (502, 503, 504):
            with self.subTest(error_code=error_code):
                self.seen_path.unlink(missing_ok=True)
                server, thread, url = self._start_server(
                    status=error_code, payload=f'{{"status": "error", "code": {error_code}}}'.encode()
                )
                try:
                    args = self.get_run_args(["--sample", "--mock-ai", "--city", "warsaw", "--sync-sheets", "--sheets-url", url])
                    res = run_pipeline(args, env_overrides=self.env_overrides, timeout=30.0)

                    self.assertEqual(res.returncode, 0, f"Pipeline crashed on HTTP {error_code}: {res.stderr}")
                    self.assertEqual(
                        len(server.request_records),
                        3,
                        f"Expected 3 attempts for HTTP {error_code}, got {len(server.request_records)}",
                    )
                finally:
                    server.shutdown()
                    server.server_close()

    def test_webhook_non_retriable_400_fast_fails_attempt_one(self) -> None:
        """HTTP 400 Bad Request triggers immediate fast-fail on attempt 1 without retry delay."""
        server, thread, url = self._start_server(status=400, payload=b'{"status": "error", "message": "Bad Request"}')
        try:
            args = self.get_run_args(["--sample", "--mock-ai", "--city", "warsaw", "--sync-sheets", "--sheets-url", url])
            t0 = time.time()
            res = run_pipeline(args, env_overrides=self.env_overrides, timeout=15.0)
            elapsed = time.time() - t0

            self.assertEqual(res.returncode, 0, f"Pipeline crashed on HTTP 400: {res.stderr}")

            # Exactly 1 attempt (no retries for 4xx client errors)
            self.assertEqual(len(server.request_records), 1, "HTTP 400 should fast-fail on attempt 1")
        finally:
            server.shutdown()
            server.server_close()

    def test_webhook_non_retriable_401_403_404_fast_fails(self) -> None:
        """HTTP 401, 403, 404 client errors fast-fail immediately on attempt 1."""
        for error_code in (401, 403, 404):
            with self.subTest(error_code=error_code):
                self.seen_path.unlink(missing_ok=True)
                server, thread, url = self._start_server(
                    status=error_code, payload=f'{{"status": "error", "code": {error_code}}}'.encode()
                )
                try:
                    args = self.get_run_args(["--sample", "--mock-ai", "--city", "warsaw", "--sync-sheets", "--sheets-url", url])
                    res = run_pipeline(args, env_overrides=self.env_overrides, timeout=15.0)

                    self.assertEqual(res.returncode, 0, f"Pipeline crashed on HTTP {error_code}: {res.stderr}")
                    self.assertEqual(
                        len(server.request_records),
                        1,
                        f"Expected exactly 1 attempt for HTTP {error_code}, got {len(server.request_records)}",
                    )
                finally:
                    server.shutdown()
                    server.server_close()

    def test_webhook_dead_port_connection_refused(self) -> None:
        """Targeting a closed/unreachable port (ConnectionRefused) is handled non-fatally."""
        dead_port = get_free_port()
        dead_url = f"http://127.0.0.1:{dead_port}/dead/webhook"

        args = self.get_run_args(["--sample", "--mock-ai", "--city", "warsaw", "--sync-sheets", "--sheets-url", dead_url])
        res = run_pipeline(args, env_overrides=self.env_overrides, timeout=30.0)

        # Pipeline must not crash
        self.assertEqual(res.returncode, 0, f"Pipeline crashed on dead port: {res.stderr}")
        combined = (res.stdout + res.stderr).lower()
        self.assertTrue(
            "failed" in combined or "error" in combined or "refused" in combined,
            f"Expected error notification in output:\n{res.stdout}\n{res.stderr}",
        )

    def test_webhook_appscript_application_error_payload(self) -> None:
        """HTTP 200 with JSON payload {"status": "error", "message": "Script error"} handled cleanly."""
        server, thread, url = self._start_server(
            status=200, payload=b'{"status": "error", "message": "Exception: Invalid spreadsheet ID"}'
        )
        try:
            args = self.get_run_args(["--sample", "--mock-ai", "--city", "warsaw", "--sync-sheets", "--sheets-url", url])
            res = run_pipeline(args, env_overrides=self.env_overrides, timeout=15.0)

            self.assertEqual(res.returncode, 0, f"Pipeline crashed on Apps Script error payload: {res.stderr}")
            self.assertIn("ERROR", (res.stdout + res.stderr).upper())
        finally:
            server.shutdown()
            server.server_close()


# ==============================================================================
# VECTOR 3: PATHOLOGICAL FILE PATHS ON WINDOWS
# ==============================================================================
class TestPathologicalFilePathsOnWindows(BaseChallengerTestCase):
    """Stress-tests pipeline against complex, unicode, spaces, and deeply-nested missing paths."""

    def test_spaces_in_directory_paths(self) -> None:
        """Directories containing whitespace ('katalog z wieloma spacjami')."""
        space_dir = self.temp_path / "katalog z wieloma spacjami" / "kolejny poziom ze spacja"
        seen_file = space_dir / "seen listings with spaces.json"
        csv_file = space_dir / "results with spaces.csv"
        json_file = space_dir / "results with spaces.json"

        args = [
            "--sample", "--mock-ai",
            "--seen-path", str(seen_file),
            "--csv-path", str(csv_file),
            "--json-path", str(json_file),
        ]
        res = run_pipeline(args, env_overrides=self.env_overrides)
        self.assertEqual(res.returncode, 0, f"Pipeline failed on space paths: {res.stderr}")

        self.assertTrue(seen_file.exists(), "Seen listings file was not created in space directory")
        self.assertTrue(csv_file.exists(), "CSV was not created in space directory")
        self.assertTrue(json_file.exists(), "JSON was not created in space directory")

        # Verify CSV has valid rows
        with open(csv_file, "r", encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(len(rows), 6)

    def test_unicode_and_diacritics_in_directory_paths(self) -> None:
        """Directories with Polish ('katalog_żółw_święto_zażółć_gęślą_jaźń') and Italian ('città_venezia') characters."""
        unicode_dir = self.temp_path / "katalog_żółw_święto_zażółć_gęślą_jaźń" / "città_venezia_café_123"
        seen_file = unicode_dir / "seen_żółw.json"
        csv_file = unicode_dir / "results_święto.csv"
        json_file = unicode_dir / "results_città.json"

        args = [
            "--sample", "--mock-ai",
            "--seen-path", str(seen_file),
            "--csv-path", str(csv_file),
            "--json-path", str(json_file),
        ]
        res = run_pipeline(args, env_overrides=self.env_overrides)
        self.assertEqual(res.returncode, 0, f"Pipeline failed on unicode paths: {res.stderr}")

        self.assertTrue(seen_file.exists(), "Seen listings file was not created in unicode directory")
        self.assertTrue(csv_file.exists(), "CSV was not created in unicode directory")
        self.assertTrue(json_file.exists(), "JSON was not created in unicode directory")

        # Ensure content can be read back cleanly with UTF-8
        with open(csv_file, "r", encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(len(rows), 6)

        # Check Polish diacritics in titles survived
        polish_rows = [r for r in rows if r["country"].lower() == "poland"]
        self.assertGreaterEqual(len(polish_rows), 1)

    def test_deeply_nested_missing_parent_hierarchy(self) -> None:
        """Deeply nested non-existent directory hierarchy (8 levels)."""
        deep_dir = self.temp_path / "level1" / "level2" / "level3" / "level4" / "level5" / "level6" / "level7" / "level8"
        seen_file = deep_dir / "seen.json"
        csv_file = deep_dir / "results.csv"
        json_file = deep_dir / "results.json"

        self.assertFalse(deep_dir.exists())

        args = [
            "--sample", "--mock-ai",
            "--seen-path", str(seen_file),
            "--csv-path", str(csv_file),
            "--json-path", str(json_file),
        ]
        res = run_pipeline(args, env_overrides=self.env_overrides)
        self.assertEqual(res.returncode, 0, f"Pipeline failed to create deep parent directory: {res.stderr}")

        self.assertTrue(deep_dir.exists(), "Deep directory hierarchy was not created")
        self.assertTrue(seen_file.exists())
        self.assertTrue(csv_file.exists())
        self.assertTrue(json_file.exists())


# ==============================================================================
# VECTOR 4: CONCURRENT SUBPROCESS EXECUTION
# ==============================================================================
class TestConcurrentSubprocessExecution(BaseChallengerTestCase):
    """Stress-tests pipeline resilience against concurrent executions."""

    def test_concurrent_isolated_subprocesses(self) -> None:
        """4 concurrent pipeline instances targeting isolated sandboxes all succeed."""
        sub_dirs = [self.temp_path / f"proc_{i}" for i in range(4)]
        for d in sub_dirs:
            d.mkdir(parents=True, exist_ok=True)

        def worker(idx: int) -> subprocess.CompletedProcess:
            sub_d = sub_dirs[idx]
            args = [
                "--sample", "--mock-ai",
                "--seen-path", str(sub_d / "seen.json"),
                "--csv-path", str(sub_d / "results.csv"),
                "--json-path", str(sub_d / "results.json"),
            ]
            env = self.env_overrides.copy()
            env["RENTSEARCH_DATA_DIR"] = str(sub_d)
            return run_pipeline(args, env_overrides=env, timeout=45.0)

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
            futures = [executor.submit(worker, i) for i in range(4)]
            results = [f.result() for f in futures]

        for i, res in enumerate(results):
            self.assertEqual(res.returncode, 0, f"Concurrent worker {i} failed: {res.stderr}")
            self.assertTrue((sub_dirs[i] / "results.csv").exists())
            self.assertTrue((sub_dirs[i] / "results.json").exists())
            self.assertTrue((sub_dirs[i] / "seen.json").exists())

    def test_concurrent_shared_store_subprocesses(self) -> None:
        """Multiple concurrent pipeline instances targeting the exact same store files."""
        # 3 parallel processes competing on the same files
        shared_seen = self.temp_path / "shared_seen.json"
        shared_csv = self.temp_path / "shared_results.csv"
        shared_json = self.temp_path / "shared_results.json"

        def shared_worker(idx: int) -> subprocess.CompletedProcess:
            args = [
                "--sample", "--mock-ai",
                "--seen-path", str(shared_seen),
                "--csv-path", str(shared_csv),
                "--json-path", str(shared_json),
            ]
            return run_pipeline(args, env_overrides=self.env_overrides, timeout=45.0)

        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as executor:
            futures = [executor.submit(shared_worker, i) for i in range(3)]
            results = [f.result() for f in futures]

        # Verify that all processes finish without unhandled crash
        # (exit codes should be 0)
        exit_codes = [r.returncode for r in results]
        for i, res in enumerate(results):
            self.assertEqual(
                res.returncode, 0,
                f"Concurrent worker {i} crashed with code {res.returncode}:\nSTDERR:\n{res.stderr}\nSTDOUT:\n{res.stdout}"
            )

        # Output files must exist and be valid JSON / CSV
        self.assertTrue(shared_seen.exists())
        self.assertTrue(shared_csv.exists())
        self.assertTrue(shared_json.exists())

        # Valid JSON structure
        with open(shared_seen, "r", encoding="utf-8") as f:
            data = json.load(f)
        self.assertGreaterEqual(len(data.get("listings", data)), 6)


if __name__ == "__main__":
    unittest.main()
