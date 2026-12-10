"""
Production Gemini API Client wrapper for Google GenAI SDK v3.0.0.
Features:
- Fast SSL cert caching for Windows Google Drive mounts
- Secure API key validation & masked logging
- Thread-safe 14 RPM rate limiter integration
- Dynamic model fallback cascade: gemini-3.5-flash -> gemini-3.8-flash -> gemini-3.1-flash-lite
- Native Pydantic v2 structured response extraction
"""

from __future__ import annotations

import logging
import os
import shutil
import tempfile
import threading
from typing import Any, List, Optional, Set, Tuple, Type, TypeVar

import certifi
import dotenv
from pydantic import BaseModel

try:
    from google import genai
    from google.genai import errors, types
except ImportError:
    genai = None  # type: ignore
    errors = None  # type: ignore
    types = None  # type: ignore

from src.ai.rate_limiter import RateLimiter, RateLimitExceededError, is_daily_quota_error

logger = logging.getLogger("rentsearch.ai.gemini_client")

T = TypeVar("T", bound=BaseModel)

DEFAULT_MODEL_CASCADE = [
    "gemini-3.5-flash",
    "gemini-2.5-flash",
    "gemini-3.5-flash-lite",
    "gemini-2.5-flash-lite",
    "gemini-3.8-flash",
    "gemini-3.1-flash-lite",
]

PLACEHOLDER_KEYS = {
    "",
    "your_gemini_api_key_here",
    "none",
    "todo",
    "replace_me",
}


def _ensure_fast_ssl_cert() -> None:
    """
    Workaround for Google Drive virtual filesystem latency on Windows.
    Copies certifi cacert.pem to local SSD temp directory if not already cached,
    preventing OpenSSL byte-by-byte seek stalls across virtual cloud drives.
    """
    tmp_cert = os.path.join(tempfile.gettempdir(), "cacert_fast.pem")
    try:
        cert_src = certifi.where()
        if not os.path.exists(tmp_cert) or os.path.getsize(tmp_cert) == 0:
            shutil.copyfile(cert_src, tmp_cert)
        os.environ["SSL_CERT_FILE"] = tmp_cert
    except Exception as exc:
        logger.debug(f"Could not cache SSL cert locally: {exc}")


class GeminiClient:
    """
    Thin, robust wrapper around google.genai.Client with rate limiting,
    error classification, and automated model fallback.
    """

    def __init__(
        self,
        api_key: Optional[str] = None,
        model: Optional[str] = None,
        rate_limiter: Optional[RateLimiter] = None,
    ) -> None:
        dotenv.load_dotenv()
        _ensure_fast_ssl_cert()

        raw_key = api_key if api_key is not None else os.getenv("GEMINI_API_KEY", "")
        self.api_key = raw_key.strip()
        extra_keys: List[str] = []
        if api_key is None:
            for item in os.getenv("GEMINI_API_KEYS", "").split(","):
                k = item.strip()
                if k and k.lower() not in PLACEHOLDER_KEYS:
                    extra_keys.append(k)
        self.api_keys: List[str] = []
        for k in ([self.api_key] if self.api_key and self.api_key.lower() not in PLACEHOLDER_KEYS else []) + extra_keys:
            if k not in self.api_keys:
                self.api_keys.append(k)
        if not self.api_key and self.api_keys:
            self.api_key = self.api_keys[0]
        self._key_idx = 0
        self._key_lock = threading.RLock()
        self._exhausted_pairs: Set[Tuple[str, str]] = set()
        self.rate_limiter = rate_limiter or RateLimiter()

        primary_model = model or os.getenv("GEMINI_MODEL", "gemini-3.5-flash")
        # Build model cascade with primary first, avoiding duplicates
        self.model_cascade: List[str] = [primary_model] + [
            m for m in DEFAULT_MODEL_CASCADE if m != primary_model
        ]

        self._client: Optional[Any] = None
        if self.is_available():
            if genai is None:
                logger.warning("google.genai SDK is not installed. Live AI calls will not be available.")
                self._client = None
            else:
                try:
                    self._client = genai.Client(api_key=self.api_key)
                    masked_key = (
                        f"{self.api_key[:4]}...{self.api_key[-4:]}"
                        if len(self.api_key) > 8
                        else "***"
                    )
                    logger.info(
                        f"GeminiClient initialized successfully with key {masked_key} "
                        f"(primary: {self.model_cascade[0]})."
                    )
                except Exception as exc:
                    logger.warning(
                        f"Failed to initialize genai.Client: {exc}. Falling back to offline mock."
                    )
                    self._client = None
        else:
            logger.info("GEMINI_API_KEY is not configured or is a placeholder. Live AI calls will not be available.")

    def is_available(self) -> bool:
        """Returns True if a valid-looking API key is present."""
        return bool(self.api_key and self.api_key.lower() not in PLACEHOLDER_KEYS)

    def generate_structured(
        self,
        contents: Any,
        response_schema: Type[T],
        temperature: float = 0.2,
        system_instruction: Optional[str] = None,
    ) -> Optional[T]:
        """
        Calls Gemini API with native Pydantic schema enforcement and rate limiter pacing.
        Cascades through available models if 404/503 occurs.
        Returns parsed Pydantic model instance or raises RuntimeError.
        """
        if not self.is_available() or self._client is None:
            raise RuntimeError(
                "GeminiClient is not available. Please configure GEMINI_API_KEY or use MockAIAnalyzer."
            )

        if types is None:
            raise RuntimeError("google.genai.types is not available.")

        config = types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=response_schema,
            temperature=temperature,
            system_instruction=system_instruction,
        )

        last_error = None
        with self._key_lock:
            start_idx = self._key_idx if self.api_keys else 0
            num_keys = max(1, len(self.api_keys))

        for offset in range(num_keys):
            active_idx = (start_idx + offset) % num_keys
            if self.api_keys and offset > 0:
                next_key = self.api_keys[active_idx]
                try:
                    with self._key_lock:
                        self._client = genai.Client(api_key=next_key)
                        self.api_key = next_key
                        self._key_idx = active_idx
                    logger.warning("Rotated Gemini API key to backup index %d due to quota limit.", active_idx)
                except Exception as rot_exc:
                    last_error = rot_exc
                    continue

            rotate_key = False
            has_backup_keys = len(self.api_keys) > 1 and (offset + 1 < num_keys)
            with self._key_lock:
                active_key = self.api_key
            for model_name in self.model_cascade:
                with self._key_lock:
                    if (active_key, model_name) in self._exhausted_pairs:
                        continue
                try:
                    with self._key_lock:
                        active_client = self._client

                    def _call():
                        return active_client.models.generate_content(
                            model=model_name,
                            contents=contents,
                            config=config,
                        )

                    response = self.rate_limiter.execute_with_retry(_call)

                    if hasattr(response, "parsed") and response.parsed is not None:
                        if isinstance(response.parsed, response_schema):
                            return response.parsed
                        if isinstance(response.parsed, dict):
                            return response_schema.model_validate(response.parsed)
                        return response.parsed

                    if hasattr(response, "text") and response.text:
                        return response_schema.model_validate_json(response.text)

                    raise ValueError("Gemini returned empty response text and null parsed object.")

                except RateLimitExceededError:
                    raise

                except Exception as exc:
                    last_error = exc
                    code = getattr(exc, "code", None)
                    exc_str = str(exc).lower()
                    is_quota_err = code == 429 or "429" in exc_str or "resource_exhausted" in exc_str or "quota" in exc_str
                    is_transient_or_missing = code in (404, 503) or any(
                        tok in exc_str for tok in ("404", "not found", "503", "unavailable", "high demand")
                    )

                    if is_quota_err:
                        if is_daily_quota_error(exc) or not has_backup_keys:
                            with self._key_lock:
                                self._exhausted_pairs.add((active_key, model_name))
                        if has_backup_keys:
                            rotate_key = True
                            break
                        logger.warning(
                            f"Model '{model_name}' hit quota limit ({type(exc).__name__}). Cascading to next Gemini model..."
                        )
                        continue

                    if is_transient_or_missing:
                        logger.warning(
                            f"Model '{model_name}' encountered {exc}. Trying next model in cascade..."
                        )
                        continue

                    raise exc

            if rotate_key:
                continue
            break

        raise RuntimeError(f"All Gemini models in cascade failed. Last error: {last_error}")
