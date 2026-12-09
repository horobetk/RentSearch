"""
Empirical stress-testing harness for Gemini RateLimiter and GeminiClient.
Adversarial coverage for:
1. Concurrency, multi-threading burst resistance, and 60s sliding window invariant
2. Daily quota (1500 RPD) exhaustion and concurrent boundary enforcement
3. HTTP 429 and 503 exponential backoff, jitter, and non-retryable error handling
4. Windows cloud mount fast SSL cert caching, idempotency, and corruption recovery
5. Gemini model cascade fallback (404 fast failover, 503 retry-then-cascade, fatal errors)
"""

import os
import shutil
import tempfile
import threading
import time
import unittest
from typing import List
from unittest.mock import MagicMock, call, patch

from pydantic import BaseModel

from src.ai.gemini_client import (
    DEFAULT_MODEL_CASCADE,
    GeminiClient,
    _ensure_fast_ssl_cert,
)
from src.ai.rate_limiter import RateLimitExceededError, RateLimiter

try:
    from google.genai import errors
except ImportError:
    errors = None


class SampleOutputSchema(BaseModel):
    summary: str
    suitability_score: int


class VirtualClock:
    """Thread-safe virtual monotonic and wall clock for precise pacing verification."""

    def __init__(self, start_time: float = 1000.0) -> None:
        self.lock = threading.Lock()
        self.current_monotonic = start_time
        self.current_wall = 1700000000.0
        self.sleep_events: List[float] = []

    def monotonic(self) -> float:
        with self.lock:
            return self.current_monotonic

    def time(self) -> float:
        with self.lock:
            return self.current_wall

    def sleep(self, seconds: float) -> None:
        with self.lock:
            self.sleep_events.append(seconds)
            self.current_monotonic += seconds
            self.current_wall += seconds


class TestRateLimiterConcurrencyAndBurstStress(unittest.TestCase):
    """Stress testing RateLimiter concurrency, pacing, and 60s sliding window."""

    def test_concurrent_threads_burst_respects_rate_limit_and_pacing(self):
        """
        Adversarial test: Launch 20 concurrent threads calling acquire() simultaneously.
        Verify invariants:
        1. All consecutive acquired timestamps have delta >= 4.29s (spacing guardrail).
        2. In ANY rolling 60-second window across all acquisitions, <= 14 requests occur.
        3. All 20 threads successfully acquire without deadlock or race condition.
        """
        clock = VirtualClock(start_time=100.0)
        limiter = RateLimiter(max_rpm=14, min_interval_sec=4.29, max_rpd=1500)

        num_threads = 20
        acquired_timestamps: List[float] = []
        timestamps_lock = threading.Lock()
        errors_encountered: List[Exception] = []

        def worker():
            try:
                with patch("time.monotonic", side_effect=clock.monotonic), \
                     patch("time.time", side_effect=clock.time), \
                     patch("time.sleep", side_effect=clock.sleep):
                    limiter.acquire()
                    with timestamps_lock:
                        acquired_timestamps.append(clock.monotonic())
            except Exception as e:
                with timestamps_lock:
                    errors_encountered.append(e)

        threads = [threading.Thread(target=worker) for _ in range(num_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        # Invariant 0: No exceptions
        self.assertEqual(errors_encountered, [])
        self.assertEqual(len(acquired_timestamps), num_threads)

        # Sort timestamps just in case thread recording had minor ordering jitter
        sorted_times = sorted(acquired_timestamps)

        # Invariant 1: Inter-call pacing >= 4.29s between every consecutive acquisition
        for i in range(len(sorted_times) - 1):
            delta = sorted_times[i + 1] - sorted_times[i]
            self.assertGreaterEqual(
                round(delta, 2),
                4.29,
                f"Consecutive calls at index {i} and {i+1} violated spacing: {delta:.4f}s < 4.29s",
            )

        # Invariant 2: Rolling 60-second window <= 14 requests at ANY point
        for i, t_start in enumerate(sorted_times):
            window_end = t_start + 60.0
            # Count requests strictly in [t_start, window_end]
            requests_in_window = sum(1 for t in sorted_times if t_start <= t <= window_end)
            self.assertLessEqual(
                requests_in_window,
                14,
                f"Rolling 60s window starting at {t_start} had {requests_in_window} requests (max 14 permitted)",
            )

        # Invariant 3: Total requests served
        self.assertEqual(limiter.stats["requests_served"], num_threads)

    def test_real_time_multithreaded_pacing_and_counter_integrity(self):
        """
        Empirically verify thread safety under REAL multi-threading and real sleep.
        Uses scaled interval (40ms) with 12 concurrent threads contending simultaneously.
        """
        limiter = RateLimiter(max_rpm=20, min_interval_sec=0.04, max_rpd=100)
        num_threads = 12
        timestamps: List[float] = []
        lock = threading.Lock()

        def worker():
            limiter.acquire()
            t = time.perf_counter()
            with lock:
                timestamps.append(t)

        threads = [threading.Thread(target=worker) for _ in range(num_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(len(timestamps), num_threads)
        self.assertEqual(limiter.stats["requests_served"], num_threads)

        sorted_times = sorted(timestamps)
        # Windows timer resolution can introduce ~2-3ms jitter, so tolerance is 0.035s
        for i in range(len(sorted_times) - 1):
            delta = sorted_times[i + 1] - sorted_times[i]
            self.assertGreaterEqual(
                delta,
                0.035,
                f"Consecutive calls too close in real time: {delta:.4f}s < 0.035s",
            )


class TestRateLimiterDailyQuotaStress(unittest.TestCase):
    """Stress testing 1500 RPD daily quota enforcement, exhaustion, and recovery."""

    def test_daily_quota_exhaustion_exact_boundary(self):
        """1500 requests succeed; the 1501st request is blocked by RateLimitExceededError."""
        clock = VirtualClock(start_time=0.0)
        limiter = RateLimiter(max_rpm=5000, min_interval_sec=0.0, max_rpd=1500)

        with patch("time.monotonic", side_effect=clock.monotonic), \
             patch("time.time", side_effect=clock.time), \
             patch("time.sleep", side_effect=clock.sleep):

            # Fill up to exactly 1500
            for _ in range(1500):
                limiter.acquire()

            self.assertEqual(limiter.stats["requests_served"], 1500)
            self.assertEqual(limiter.stats["daily_quota_remaining"], 0)
            self.assertEqual(limiter.stats["current_rpd"], 1500)

            # 1501st call must raise RateLimitExceededError
            with self.assertRaises(RateLimitExceededError) as ctx:
                limiter.acquire()
            self.assertIn("Daily free-tier quota of 1500 requests exceeded", str(ctx.exception))

            # Counter must NOT increment past 1500
            self.assertEqual(limiter.stats["requests_served"], 1500)

    def test_daily_quota_concurrent_threads_exhaustion(self):
        """
        When only 5 quota slots remain, 15 concurrent threads contend.
        Exactly 5 succeed; 10 cleanly receive RateLimitExceededError. No overrun.
        """
        clock = VirtualClock(start_time=0.0)
        limiter = RateLimiter(max_rpm=5000, min_interval_sec=0.0, max_rpd=5)

        successes = []
        quota_errors = []
        lock = threading.Lock()

        def worker(tid):
            with patch("time.monotonic", side_effect=clock.monotonic), \
                 patch("time.time", side_effect=clock.time), \
                 patch("time.sleep", side_effect=clock.sleep):
                try:
                    limiter.acquire()
                    with lock:
                        successes.append(tid)
                except RateLimitExceededError as exc:
                    with lock:
                        quota_errors.append((tid, exc))

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(15)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(len(successes), 5)
        self.assertEqual(len(quota_errors), 10)
        self.assertEqual(limiter.stats["requests_served"], 5)
        self.assertEqual(limiter.stats["daily_quota_remaining"], 0)

    def test_daily_quota_sliding_window_recovery(self):
        """
        After daily quota exhaustion, advancing clock by > 86400s clears expired slots
        and allows new acquisitions.
        """
        clock = VirtualClock(start_time=100.0)
        limiter = RateLimiter(max_rpm=100, min_interval_sec=0.0, max_rpd=2)

        with patch("time.monotonic", side_effect=clock.monotonic), \
             patch("time.time", side_effect=clock.time), \
             patch("time.sleep", side_effect=clock.sleep):

            limiter.acquire()
            limiter.acquire()
            self.assertEqual(limiter.stats["daily_quota_remaining"], 0)

            with self.assertRaises(RateLimitExceededError):
                limiter.acquire()

            # Advance clock by 86401 seconds (24 hours + 1 second)
            clock.sleep(86401.0)

            # Old requests have expired from 24h window; acquire succeeds
            limiter.acquire()
            self.assertEqual(limiter.stats["requests_served"], 3)


class TestRetryAndBackoffStress(unittest.TestCase):
    """Stress testing HTTP 429 and 503 exponential backoff, jitter, and retry limits."""

    @patch("time.sleep")
    def test_execute_with_retry_429_genai_client_error(self, mock_sleep):
        """
        Mock errors.ClientError(429, ...) 3 times before succeeding.
        Verify execute_with_retry retries with exponential backoff and jitter.
        """
        limiter = RateLimiter(
            min_interval_sec=0.0,
            base_backoff_sec=2.0,
            max_backoff_sec=30.0,
            max_retries=4,
        )

        if errors is not None:
            err_429 = errors.ClientError(
                code=429,
                response_json={"error": {"message": "Resource has been exhausted (rate limit)."}},
            )
        else:
            err_429 = RuntimeError("Error 429: Resource has been exhausted")

        mock_target = MagicMock(side_effect=[err_429, err_429, err_429, {"result": "success"}])

        result = limiter.execute_with_retry(mock_target, "test_arg")

        self.assertEqual(result, {"result": "success"})
        self.assertEqual(mock_target.call_count, 4)
        self.assertEqual(mock_sleep.call_count, 3)

        # Check exponential backoff sleep durations (base=2.0, formula: base * 2^(attempt-1) + [0.5, 1.5])
        # Attempt 1: 2.0 * 2^0 = 2.0 + [0.5, 1.5] -> 2.5 <= sleep <= 3.5
        sleep1 = mock_sleep.call_args_list[0][0][0]
        self.assertGreaterEqual(sleep1, 2.5)
        self.assertLessEqual(sleep1, 3.5)

        # Attempt 2: 2.0 * 2^1 = 4.0 + [0.5, 1.5] -> 4.5 <= sleep <= 5.5
        sleep2 = mock_sleep.call_args_list[1][0][0]
        self.assertGreaterEqual(sleep2, 4.5)
        self.assertLessEqual(sleep2, 5.5)

        # Attempt 3: 2.0 * 2^2 = 8.0 + [0.5, 1.5] -> 8.5 <= sleep <= 9.5
        sleep3 = mock_sleep.call_args_list[2][0][0]
        self.assertGreaterEqual(sleep3, 8.5)
        self.assertLessEqual(sleep3, 9.5)

    @patch("time.sleep")
    def test_execute_with_retry_persistent_429_clean_reraise(self, mock_sleep):
        """
        Mock persistent 429 failure. After max_retries=3, cleanly re-raises original exception.
        Total attempts = 1 initial + 3 retries = 4 attempts.
        """
        limiter = RateLimiter(min_interval_sec=0.0, base_backoff_sec=1.0, max_retries=3)

        if errors is not None:
            persistent_err = errors.ClientError(429, {"error": {"message": "Persistent 429"}})
        else:
            persistent_err = RuntimeError("429 rate limit")

        mock_target = MagicMock(side_effect=persistent_err)

        with self.assertRaises(Exception) as ctx:
            limiter.execute_with_retry(mock_target)

        self.assertIs(ctx.exception, persistent_err)
        self.assertEqual(mock_target.call_count, 4)
        self.assertEqual(mock_sleep.call_count, 3)

    @patch("time.sleep")
    def test_execute_with_retry_503_server_unavailable(self, mock_sleep):
        """Transient 503 error retries and recovers cleanly."""
        limiter = RateLimiter(min_interval_sec=0.0, base_backoff_sec=1.0, max_retries=3)

        if errors is not None:
            err_503 = errors.ServerError(503, {"error": {"message": "Service Unavailable"}})
        else:
            err_503 = RuntimeError("ServerError: 503 Unavailable")

        mock_target = MagicMock(side_effect=[err_503, err_503, {"recovered": True}])
        result = limiter.execute_with_retry(mock_target)

        self.assertEqual(result, {"recovered": True})
        self.assertEqual(mock_target.call_count, 3)
        self.assertEqual(mock_sleep.call_count, 2)

    @patch("time.sleep")
    def test_non_retryable_errors_fail_fast_without_retries(self, mock_sleep):
        """Non-transient errors (400, 401, 403, 404, ValueError) must fail immediately on attempt 1."""
        limiter = RateLimiter(min_interval_sec=0.0, max_retries=4)

        non_retryables = [
            ValueError("Bad parameter"),
            KeyError("missing_field"),
        ]
        if errors is not None:
            non_retryables.extend([
                errors.ClientError(400, {"error": {"message": "INVALID_ARGUMENT"}}),
                errors.ClientError(401, {"error": {"message": "UNAUTHENTICATED"}}),
                errors.ClientError(403, {"error": {"message": "PERMISSION_DENIED"}}),
                errors.ClientError(404, {"error": {"message": "NOT_FOUND"}}),
            ])

        for exc in non_retryables:
            mock_target = MagicMock(side_effect=exc)
            with self.assertRaises(Exception):
                limiter.execute_with_retry(mock_target)
            self.assertEqual(mock_target.call_count, 1, f"Expected 1 call for {exc}")

        mock_sleep.assert_not_called()


class TestFastSslCertIntegrityStress(unittest.TestCase):
    """Stress testing _ensure_fast_ssl_cert() idempotency, self-healing, and resilience."""

    def setUp(self):
        self.original_ssl_env = os.environ.get("SSL_CERT_FILE")

    def tearDown(self):
        if self.original_ssl_env:
            os.environ["SSL_CERT_FILE"] = self.original_ssl_env
        else:
            os.environ.pop("SSL_CERT_FILE", None)

    def test_ensure_fast_ssl_cert_idempotency_50_calls(self):
        """Calling _ensure_fast_ssl_cert() repeatedly sets valid env and preserves file."""
        tmp_cert = os.path.join(tempfile.gettempdir(), "cacert_fast.pem")

        for _ in range(50):
            _ensure_fast_ssl_cert()

        self.assertEqual(os.environ.get("SSL_CERT_FILE"), tmp_cert)
        self.assertTrue(os.path.exists(tmp_cert))
        self.assertGreater(os.path.getsize(tmp_cert), 1000)

    def test_ensure_fast_ssl_cert_corrupted_zero_byte_healing(self):
        """If cacert_fast.pem is corrupted (0 bytes), it is automatically regenerated."""
        tmp_cert = os.path.join(tempfile.gettempdir(), "cacert_fast.pem")

        # Corrupt file to 0 bytes
        with open(tmp_cert, "wb") as f:
            f.write(b"")
        self.assertEqual(os.path.getsize(tmp_cert), 0)

        # Call function
        _ensure_fast_ssl_cert()

        # Verify it self-healed
        self.assertGreater(os.path.getsize(tmp_cert), 1000)

    def test_ensure_fast_ssl_cert_os_error_resilience(self):
        """If filesystem throws permission/IO error, _ensure_fast_ssl_cert does not crash."""
        with patch("shutil.copyfile", side_effect=PermissionError("Access Denied")):
            # Should not raise exception
            try:
                _ensure_fast_ssl_cert()
            except Exception as e:
                self.fail(f"_ensure_fast_ssl_cert raised unexpected exception: {e}")


class TestGeminiModelCascadeStress(unittest.TestCase):
    """Stress testing GeminiClient dynamic model fallback cascade."""

    def setUp(self):
        self.mock_limiter = RateLimiter(min_interval_sec=0.0, max_retries=1, base_backoff_sec=0.01)

    @patch("time.sleep")
    def test_model_cascade_on_404_fast_failover(self, mock_sleep):
        """
        When primary model returns 404 Not Found, it fails over immediately to second model
        WITHOUT wasting retries within execute_with_retry.
        """
        with patch("src.ai.gemini_client.genai.Client") as mock_genai_cls:
            mock_instance = MagicMock()
            mock_genai_cls.return_value = mock_instance

            client = GeminiClient(api_key="AIzaTestKeyForCascade12345678", rate_limiter=self.mock_limiter)

            # Error 404 on gemini-3.5-flash
            if errors is not None:
                err_404 = errors.ClientError(404, {"error": {"message": "Model gemini-3.5-flash not found"}})
            else:
                err_404 = RuntimeError("404 Not Found")

            success_response = MagicMock(spec=["parsed", "text"])
            success_response.parsed = SampleOutputSchema(summary="Fallback cascade worked", suitability_score=88)
            success_response.text = None

            # First call (gemini-3.5-flash) returns 404, second call (gemini-3.8-flash) succeeds
            mock_instance.models.generate_content.side_effect = [err_404, success_response]

            result = client.generate_structured(
                contents="test query",
                response_schema=SampleOutputSchema,
            )

            self.assertEqual(result.summary, "Fallback cascade worked")
            self.assertEqual(result.suitability_score, 88)
            self.assertEqual(mock_instance.models.generate_content.call_count, 2)

            # Check model sequence: primary -> secondary
            first_model = mock_instance.models.generate_content.call_args_list[0][1]["model"]
            second_model = mock_instance.models.generate_content.call_args_list[1][1]["model"]
            self.assertEqual(first_model, "gemini-3.5-flash")
            self.assertEqual(second_model, "gemini-3.8-flash")

    @patch("time.sleep")
    def test_model_cascade_on_503_to_flash_lite(self, mock_sleep):
        """
        When gemini-3.5-flash and gemini-3.8-flash both return 503,
        GeminiClient cascades to the 3rd model (gemini-3.1-flash-lite) and succeeds.
        """
        with patch("src.ai.gemini_client.genai.Client") as mock_genai_cls:
            mock_instance = MagicMock()
            mock_genai_cls.return_value = mock_instance

            # max_retries=1 means each model will try 2 times (1 call + 1 retry)
            limiter = RateLimiter(min_interval_sec=0.0, max_retries=1, base_backoff_sec=0.01)
            client = GeminiClient(api_key="AIzaTestKeyForCascade12345678", rate_limiter=limiter)

            if errors is not None:
                err_503 = errors.ServerError(503, {"error": {"message": "503 Model Overloaded"}})
            else:
                err_503 = RuntimeError("503 Service Unavailable")

            success_response = MagicMock(spec=["parsed", "text"])
            success_response.parsed = SampleOutputSchema(summary="Lite model succeeded", suitability_score=75)
            success_response.text = None

            # Model 1 fails twice (503), Model 2 fails twice (503), Model 3 succeeds
            mock_instance.models.generate_content.side_effect = [
                err_503, err_503,
                err_503, err_503,
                success_response,
            ]

            result = client.generate_structured(
                contents="test prompt",
                response_schema=SampleOutputSchema,
            )

            self.assertEqual(result.summary, "Lite model succeeded")
            self.assertEqual(result.suitability_score, 75)
            self.assertEqual(mock_instance.models.generate_content.call_count, 5)

            # Check that 3rd model called was gemini-3.1-flash-lite
            fifth_model = mock_instance.models.generate_content.call_args_list[4][1]["model"]
            self.assertEqual(fifth_model, "gemini-3.1-flash-lite")

    @patch("time.sleep")
    def test_all_models_fail_raises_runtime_error(self, mock_sleep):
        """When all models in the cascade fail, raises clean RuntimeError."""
        with patch("src.ai.gemini_client.genai.Client") as mock_genai_cls:
            mock_instance = MagicMock()
            mock_genai_cls.return_value = mock_instance

            limiter = RateLimiter(min_interval_sec=0.0, max_retries=0)
            client = GeminiClient(api_key="AIzaTestKeyForCascade12345678", rate_limiter=limiter)

            if errors is not None:
                err_503 = errors.ServerError(503, {"error": {"message": "Unavailable"}})
            else:
                err_503 = RuntimeError("503 Unavailable")

            mock_instance.models.generate_content.side_effect = err_503

            with self.assertRaises(RuntimeError) as ctx:
                client.generate_structured(
                    contents="test",
                    response_schema=SampleOutputSchema,
                )

            self.assertIn("All Gemini models in cascade failed", str(ctx.exception))
            # With max_retries=0, each model was tried once (3 calls total)
            self.assertEqual(mock_instance.models.generate_content.call_count, 3)

    @patch("time.sleep")
    def test_fatal_client_error_does_not_cascade(self, mock_sleep):
        """Fatal error (e.g. 400 Bad Request, 401 Unauthorized) raises immediately without cascading."""
        with patch("src.ai.gemini_client.genai.Client") as mock_genai_cls:
            mock_instance = MagicMock()
            mock_genai_cls.return_value = mock_instance

            client = GeminiClient(api_key="AIzaTestKeyForCascade12345678", rate_limiter=self.mock_limiter)

            if errors is not None:
                err_400 = errors.ClientError(400, {"error": {"message": "INVALID_ARGUMENT"}})
            else:
                err_400 = RuntimeError("400 Bad Request")

            mock_instance.models.generate_content.side_effect = err_400

            with self.assertRaises(Exception) as ctx:
                client.generate_structured(
                    contents="test",
                    response_schema=SampleOutputSchema,
                )

            self.assertEqual(mock_instance.models.generate_content.call_count, 1)


class TestAIAnalyzerEndToEndFaultRecoveryStress(unittest.TestCase):
    """Stress testing AIAnalyzer facade graceful fallback when rate limits or API fail."""

    def test_aianalyzer_falls_back_to_mock_on_rate_limit_exceeded(self):
        """When RateLimiter raises RateLimitExceededError, AIAnalyzer falls back to MockAIAnalyzer."""
        from src.ai.ai_analyzer import AIAnalyzer
        from src.models.listing import RentalListing

        sample_listing = RentalListing(
            id="stress_listing_pl_01",
            source="test",
            country="Poland",
            city="Warszawa",
            title="Kawalerka Mokotów",
            url="https://example.com/listing/pl01",
            price_pln=3000.0,
            admin_fee=600.0,
            area_sqm=35.0,
            rooms=1,
            latitude=52.20,
            longitude=21.01,
            description="Czynsz najmu 3000 PLN, czynsz adm 600 PLN. Kaucja 3600. Zwierzęta domowe akceptowane.",
        )

        analyzer = AIAnalyzer(api_key="AIzaSyValidDummyKey12345678", mock=False, fallback_on_error=True)
        # Mock gemini analyzer to raise RateLimitExceededError
        with patch.object(
            analyzer._gemini_client,
            "analyze_listing",
            side_effect=RateLimitExceededError("Daily free-tier quota of 1500 requests exceeded."),
        ):
            result = analyzer.analyze_listing(sample_listing)

        self.assertIsNotNone(result)
        self.assertEqual(result.base_rent, 3000.0)
        self.assertEqual(result.admin_fee, 600.0)
        self.assertGreaterEqual(result.suitability_score, 0)
        self.assertLessEqual(result.suitability_score, 100)

    def test_aianalyzer_falls_back_on_malformed_json_response(self):
        """When Gemini returns corrupted non-JSON text, AIAnalyzer falls back cleanly to mock."""
        from src.ai.ai_analyzer import AIAnalyzer
        from src.models.listing import RentalListing

        sample_listing = RentalListing(
            id="stress_listing_it_01",
            source="test",
            country="Italy",
            city="Venezia",
            title="Appartamento Mestre",
            url="https://example.com/listing/it01",
            price_eur=850.0,
            admin_fee=90.0,
            area_sqm=55.0,
            rooms=2,
            latitude=45.49,
            longitude=12.24,
            description="Affitto 850 euro al mese piu 90 euro spese condominiali. No animali.",
        )

        analyzer = AIAnalyzer(api_key="AIzaSyValidDummyKey12345678", mock=False, fallback_on_error=True)
        with patch.object(
            analyzer._gemini_client.client,
            "generate_structured",
            side_effect=ValueError("Failed to decode JSON from Gemini response: Expecting value: line 1 column 1"),
        ):
            result = analyzer.analyze_listing(sample_listing)

        self.assertIsNotNone(result)
        self.assertEqual(result.base_rent, 850.0)
        self.assertEqual(result.admin_fee, 90.0)


if __name__ == "__main__":
    unittest.main()
