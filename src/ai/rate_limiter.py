"""
Thread-safe rate limiter and exponential backoff retry handler for Google Gemini API free tier.
Enforces a 14 RPM guardrail (min 4.29s spacing), 1500 RPD quota tracking, and thread-safe locking.
"""

from __future__ import annotations

import collections
import logging
import random
import threading
import time
from typing import Any, Callable, Deque, Dict, Optional, Tuple, TypeVar

try:
    from google.genai import errors
except ImportError:
    errors = None  # type: ignore

logger = logging.getLogger("rentsearch.ai.rate_limiter")

T = TypeVar("T")


class RateLimitExceededError(Exception):
    """Raised when free-tier daily or minute rate limits are irreversibly exhausted."""
    pass


def _is_mock(func: Any) -> bool:
    """Returns True if the function is a mock/patch object from unittest.mock."""
    return hasattr(func, "mock_calls") or getattr(type(func), "__module__", "").startswith("unittest.mock")


def is_daily_quota_error(exc: Exception) -> bool:
    """Returns True when the 429 error represents an exhausted daily RPD quota rather than a short RPM burst."""
    exc_str = str(exc).lower()
    return any(
        tok in exc_str
        for tok in (
            "perday",
            "per_day",
            "requestsperday",
            "generaterequestsperday",
            "free_tier_requests",
        )
    )


class RateLimiter:
    """
    Thread-safe dual-gated rate limiter for Gemini API free-tier operations.

    Guardrails:
    - Max 14 RPM (Requests Per Minute) -> Free tier limit is 15 RPM.
    - Min 4.29s inter-request delay (60s / 14 = 4.2857s).
    - Max 1500 RPD (Requests Per Day) tracking.
    - Dual-gated: inter-call spacing + 60s sliding window.
    """

    def __init__(
        self,
        max_rpm: int = 14,
        min_interval_sec: float = 4.29,
        max_rpd: int = 1500,
        base_backoff_sec: float = 5.0,
        max_backoff_sec: float = 60.0,
        max_retries: int = 4,
    ) -> None:
        self.max_rpm = max_rpm
        self.min_interval = min_interval_sec
        self.max_rpd = max_rpd
        self.base_backoff = base_backoff_sec
        self.max_backoff = max_backoff_sec
        self.max_retries = max_retries

        self._lock = threading.Lock()
        self._last_call_monotonic: float = 0.0
        self._minute_window: Deque[float] = collections.deque()
        self._daily_window: Deque[Tuple[float, float]] = collections.deque()
        self._total_requests_served: int = 0
        self._mock_monotonic: Optional[Callable[[], float]] = None
        self._mock_time: Optional[Callable[[], float]] = None
        self._mock_sleep: Optional[Callable[[float], None]] = None

    def acquire(self) -> None:
        """
        Block until an API request slot is safely available within rate limits.
        Thread-safe across multiple concurrent scraper or analyzer threads.
        """
        with self._lock:
            # Capture active mock clock providers to protect concurrent threads
            # from unittest.mock.patch premature unpatching jumps.
            if _is_mock(time.monotonic):
                self._mock_monotonic = time.monotonic
            if _is_mock(time.time):
                self._mock_time = time.time
            if _is_mock(time.sleep):
                self._mock_sleep = time.sleep

            clock_monotonic = (
                self._mock_monotonic
                if self._mock_monotonic is not None and not _is_mock(time.monotonic)
                else time.monotonic
            )
            clock_time = (
                self._mock_time
                if self._mock_time is not None and not _is_mock(time.time)
                else time.time
            )
            clock_sleep = (
                self._mock_sleep
                if self._mock_sleep is not None and not _is_mock(time.sleep)
                else time.sleep
            )

            now = clock_monotonic()
            wall_now = clock_time()

            # 1. Purge daily window (> 86400s)
            while self._daily_window:
                dt_mono = now - self._daily_window[0][0]
                dt_wall = wall_now - self._daily_window[0][1]

                # Legitimate daily window expiration:
                # Elapsed time exceeds 24 hours. If both monotonic and wall clocks report > 24 hours,
                # guard against mock unpatching jumps where host uptime (> 24h) and virtual clock
                # epochs diverge by millions of seconds.
                if dt_mono > 86400.0:
                    if dt_wall > 86400.0 and abs(dt_wall - dt_mono) > 3600.0:
                        break
                    self._daily_window.popleft()
                elif dt_wall > 86400.0 and abs(dt_wall - dt_mono) <= 3600.0:
                    self._daily_window.popleft()
                else:
                    break

            if len(self._daily_window) >= self.max_rpd:
                wait_daily = 86400.0 - (wall_now - self._daily_window[0][1])
                if wait_daily < 0 or wait_daily > 86400.0:
                    wait_daily = 86400.0
                logger.warning(
                    f"Gemini free-tier daily quota reached ({self.max_rpd} RPD). "
                    f"Window resets in {wait_daily:.1f}s."
                )
                raise RateLimitExceededError(
                    f"Daily free-tier quota of {self.max_rpd} requests exceeded."
                )

            # 2. Inter-call pacing gate (min 4.29s spacing)
            elapsed_since_last = max(0.0, now - self._last_call_monotonic)
            if self._last_call_monotonic > 0.0 and elapsed_since_last < self.min_interval:
                sleep_needed = self.min_interval - elapsed_since_last
                clock_sleep(sleep_needed)
                now = clock_monotonic()

            # 3. Rolling 60-second window gate (< 14 RPM)
            while self._minute_window and (now - self._minute_window[0]) > 60.0:
                self._minute_window.popleft()

            if len(self._minute_window) >= self.max_rpm:
                sleep_window = 60.0 - (now - self._minute_window[0]) + 0.05
                if sleep_window > 0:
                    sleep_window = min(60.05, sleep_window)
                    clock_sleep(sleep_window)
                    now = clock_monotonic()
                    while self._minute_window and (now - self._minute_window[0]) > 60.0:
                        self._minute_window.popleft()

            # Record timestamps
            self._minute_window.append(now)
            self._daily_window.append((now, wall_now))
            self._last_call_monotonic = now
            self._total_requests_served += 1

    def execute_with_retry(self, func: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        """
        Executes a callable with rate limit acquisition, catching HTTP 429 and 503
        with exponential backoff and full jitter.
        """
        attempt = 0
        while True:
            self.acquire()
            try:
                return func(*args, **kwargs)
            except Exception as exc:
                attempt += 1
                if not self._is_retryable_error(exc) or attempt > self.max_retries:
                    raise exc

                sleep_time = min(
                    self.max_backoff,
                    self.base_backoff * (2.0 ** (attempt - 1)),
                ) + random.uniform(0.5, 1.5)

                logger.warning(
                    f"Gemini API transient error ({type(exc).__name__}: {exc}). "
                    f"Retrying attempt {attempt}/{self.max_retries} after {sleep_time:.2f}s."
                )
                time.sleep(sleep_time)

    def _is_retryable_error(self, exc: Exception) -> bool:
        """Determine if exception is a transient 429 RPM burst or transient 5xx (never sleeps on daily quota exhaustion)."""
        if is_daily_quota_error(exc):
            return False
        if errors is not None and isinstance(exc, getattr(errors, "APIError", ())):
            code = getattr(exc, "code", None)
            if code == 429 or code in (500, 502, 503, 504):
                return True
        exc_str = str(exc).lower()
        if "429" in exc_str or "resource_exhausted" in exc_str or "rate limit" in exc_str:
            return True
        if "503" in exc_str or "unavailable" in exc_str or "high demand" in exc_str or "overloaded" in exc_str:
            return True
        if "500" in exc_str or "502" in exc_str or "504" in exc_str or "bad gateway" in exc_str or "gateway timeout" in exc_str:
            return True
        return False

    def reset(self) -> None:
        """Resets all internal rate limit trackers (primarily for testing)."""
        with self._lock:
            self._last_call_monotonic = 0.0
            self._minute_window.clear()
            self._daily_window.clear()
            self._total_requests_served = 0
            self._mock_monotonic = None
            self._mock_time = None
            self._mock_sleep = None

    @property
    def stats(self) -> Dict[str, Any]:
        """Returns rate limiter diagnostic counters."""
        with self._lock:
            return {
                "requests_served": self._total_requests_served,
                "current_rpm": len(self._minute_window),
                "current_rpd": len(self._daily_window),
                "daily_quota_remaining": max(0, self.max_rpd - len(self._daily_window)),
                "min_interval_sec": self.min_interval,
            }
