"""
Unit tests for Gemini free-tier RateLimiter (pacing, rolling window, exponential backoff, thread safety).
All tests are 100% hermetic with zero network calls.
"""

import threading
import time
import unittest
from unittest.mock import MagicMock, call, patch

from src.ai.rate_limiter import RateLimitExceededError, RateLimiter

try:
    from google.genai import errors
except ImportError:
    errors = None


class TestRateLimiter(unittest.TestCase):
    """Hermetic tests for RateLimiter."""

    def setUp(self):
        self.limiter = RateLimiter(
            max_rpm=14,
            min_interval_sec=4.29,
            max_rpd=1500,
            base_backoff_sec=1.0,
            max_backoff_sec=10.0,
            max_retries=3,
        )

    def test_initial_state_and_stats(self):
        stats = self.limiter.stats
        self.assertEqual(stats["requests_served"], 0)
        self.assertEqual(stats["current_rpm"], 0)
        self.assertEqual(stats["current_rpd"], 0)
        self.assertEqual(stats["daily_quota_remaining"], 1500)
        self.assertEqual(stats["min_interval_sec"], 4.29)

    @patch("time.sleep")
    def test_inter_call_pacing(self, mock_sleep):
        """Verify minimum spacing of 4.29s between consecutive calls."""
        # First call has no delay
        with patch("time.monotonic", side_effect=[100.0, 100.0]):
            self.limiter.acquire()
        mock_sleep.assert_not_called()

        # Second call arrives 1.0s later -> needs 3.29s sleep
        with patch("time.monotonic", side_effect=[101.0, 104.29]):
            self.limiter.acquire()

        mock_sleep.assert_called_once()
        sleep_arg = mock_sleep.call_args[0][0]
        self.assertAlmostEqual(sleep_arg, 3.29, places=2)
        self.assertEqual(self.limiter.stats["requests_served"], 2)

    @patch("time.sleep")
    def test_rolling_window_rpm_limit(self, mock_sleep):
        """When reaching max_rpm in under 60 seconds, limiter sleeps until window resets."""
        limiter = RateLimiter(max_rpm=3, min_interval_sec=0.0)

        # 3 calls consume the RPM limit
        for i in range(3):
            with patch("time.monotonic", return_value=10.0 + i):
                limiter.acquire()

        self.assertEqual(limiter.stats["current_rpm"], 3)

        # 4th call at t=12.0s needs to wait until oldest (t=10.0s) + 60s -> sleep 48.05s
        with patch("time.monotonic", side_effect=[12.0, 70.05, 70.05]):
            limiter.acquire()

        self.assertTrue(mock_sleep.called)
        found_window_sleep = any(args[0] >= 48.0 for args, _ in mock_sleep.call_args_list)
        self.assertTrue(found_window_sleep)

    def test_daily_quota_exhaustion_raises_error(self):
        """When 1500 calls are recorded in 24 hours, RateLimitExceededError is raised."""
        limiter = RateLimiter(max_rpm=2000, min_interval_sec=0.0, max_rpd=5)

        with patch("time.sleep"):
            for _ in range(5):
                limiter.acquire()

            self.assertEqual(limiter.stats["current_rpd"], 5)
            self.assertEqual(limiter.stats["daily_quota_remaining"], 0)

            with self.assertRaises(RateLimitExceededError):
                limiter.acquire()

    def test_thread_safety_concurrent_acquisitions(self):
        """Multiple concurrent threads acquire slots without race conditions or corrupted counters."""
        limiter = RateLimiter(max_rpm=500, min_interval_sec=0.0, max_rpd=1000)
        num_threads = 5
        calls_per_thread = 20

        def worker():
            for _ in range(calls_per_thread):
                limiter.acquire()

        threads = [threading.Thread(target=worker) for _ in range(num_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(limiter.stats["requests_served"], num_threads * calls_per_thread)
        self.assertEqual(limiter.stats["current_rpm"], num_threads * calls_per_thread)

    @patch("time.sleep")
    def test_execute_with_retry_success(self, mock_sleep):
        mock_func = MagicMock(return_value={"status": "ok"})
        result = self.limiter.execute_with_retry(mock_func, "arg1", key="val")

        self.assertEqual(result, {"status": "ok"})
        mock_func.assert_called_once_with("arg1", key="val")
        mock_sleep.assert_not_called()

    @patch("time.sleep")
    def test_execute_with_retry_on_429(self, mock_sleep):
        """Transient HTTP 429 retries and succeeds on subsequent attempt."""
        limiter = RateLimiter(min_interval_sec=0.0, max_retries=3, base_backoff_sec=1.0)
        err_429 = RuntimeError("Error 429: Resource has been exhausted (e.g. check quota).")
        mock_func = MagicMock(side_effect=[err_429, {"success": True}])

        result = limiter.execute_with_retry(mock_func)

        self.assertEqual(result, {"success": True})
        self.assertEqual(mock_func.call_count, 2)
        mock_sleep.assert_called_once()
        sleep_val = mock_sleep.call_args[0][0]
        self.assertGreater(sleep_val, 0.5)

    @patch("time.sleep")
    def test_execute_with_retry_on_503(self, mock_sleep):
        """Transient HTTP 503 high demand retries and succeeds."""
        limiter = RateLimiter(min_interval_sec=0.0, max_retries=3, base_backoff_sec=1.0)
        err_503 = RuntimeError("ServerError: 503 The model is currently experiencing high demand.")
        mock_func = MagicMock(side_effect=[err_503, err_503, {"done": True}])

        result = limiter.execute_with_retry(mock_func)

        self.assertEqual(result, {"done": True})
        self.assertEqual(mock_func.call_count, 3)
        self.assertEqual(mock_sleep.call_count, 2)

    @patch("time.sleep")
    def test_execute_with_retry_non_retryable_error_fails_immediately(self, mock_sleep):
        """Non-retryable exceptions (e.g. ValueError) fail immediately with no retries."""
        mock_func = MagicMock(side_effect=ValueError("Invalid parameters provided"))

        with self.assertRaises(ValueError):
            self.limiter.execute_with_retry(mock_func)

        self.assertEqual(mock_func.call_count, 1)
        mock_sleep.assert_not_called()

    @patch("time.sleep")
    def test_execute_with_retry_exhausted_retries_raises(self, mock_sleep):
        """Persistent 429 beyond max_retries re-raises the exception."""
        limiter = RateLimiter(min_interval_sec=0.0, max_retries=3, base_backoff_sec=1.0)
        err_429 = RuntimeError("Rate limit 429 RESOURCE_EXHAUSTED")
        mock_func = MagicMock(side_effect=err_429)

        with self.assertRaises(RuntimeError):
            limiter.execute_with_retry(mock_func)

        # 1 initial call + 3 retries = 4 total attempts
        self.assertEqual(mock_func.call_count, 4)
        self.assertEqual(mock_sleep.call_count, 3)

    def test_reset_clears_state(self):
        limiter = RateLimiter(max_rpm=10, min_interval_sec=0.0)
        limiter.acquire()
        limiter.acquire()
        self.assertEqual(limiter.stats["requests_served"], 2)

        limiter.reset()
        self.assertEqual(limiter.stats["requests_served"], 0)
        self.assertEqual(limiter.stats["current_rpm"], 0)


if __name__ == "__main__":
    unittest.main()
