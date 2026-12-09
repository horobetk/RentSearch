"""
Unified AI Analyzer facade for RentSearch.
Transparently routes between Google Gemini Flash and MockAIAnalyzer with
automatic fallback on quota exhaustion, network issues, or missing API keys.
"""

from __future__ import annotations

import logging
import os
from typing import List, Optional

from src.ai.free_providers import FreeMultiProviderAnalyzer
from src.ai.image_handler import ImageHandler
from src.ai.mock_analyzer import MockAIAnalyzer
from src.models.listing import MultimodalAnalysis, RentalListing

logger = logging.getLogger("rentsearch.ai.analyzer")

PLACEHOLDER_KEYS = {
    "",
    "your_gemini_api_key_here",
    "none",
    "todo",
    "replace_me",
}


class AIAnalyzer:
    """
    Facade managing multimodal analysis.
    Cascades across:
      1. Live Gemini Flash (with GEMINI_API_KEYS rotation)
      2. Free OpenRouter / Groq / Mistral Vision fallback providers
      3. Offline deterministic MockAIAnalyzer (if fallback_on_error=True or mock=True)
    """

    def __init__(
        self,
        api_key: Optional[str] = None,
        mock: Optional[bool] = None,
        model_name: Optional[str] = None,
        fallback_on_error: bool = True,
        max_images: int = 4,
    ) -> None:
        self.fallback_on_error = fallback_on_error
        self.mock_analyzer = MockAIAnalyzer()
        self.image_handler = ImageHandler(max_images=max_images)
        self.free_analyzer = FreeMultiProviderAnalyzer(image_handler=self.image_handler)
        self._gemini_client = None

        # 1. Check mock triggers
        env_mock = os.getenv("MOCK_AI", "").strip().lower() in ("true", "1", "yes")
        resolved_key = (api_key or os.getenv("GEMINI_API_KEY", "")).strip()
        extra_keys = [k.strip() for k in os.getenv("GEMINI_API_KEYS", "").split(",") if k.strip() and k.strip().lower() not in PLACEHOLDER_KEYS]
        has_gemini_key = (resolved_key.lower() not in PLACEHOLDER_KEYS) or bool(extra_keys)
        has_free_provider = self.free_analyzer.is_available()

        if mock is True or env_mock or (not has_gemini_key and not has_free_provider):
            logger.info("Initializing AIAnalyzer in MOCK mode (offline deterministic engine).")
            self._mode = "mock"
            return

        if has_gemini_key:
            try:
                from src.ai.gemini_analyzer import GeminiAnalyzer

                self._gemini_client = GeminiAnalyzer(
                    api_key=resolved_key if resolved_key.lower() not in PLACEHOLDER_KEYS else None,
                    model_name=model_name or os.getenv("GEMINI_MODEL", "gemini-3.5-flash"),
                    image_handler=self.image_handler,
                )
                self._mode = "gemini"
                logger.info("Initializing AIAnalyzer in LIVE GEMINI mode.")
                return
            except (ImportError, Exception) as e:
                logger.warning(
                    f"Unable to initialize GeminiAnalyzer ({type(e).__name__}: {e})."
                )
                self._gemini_client = None

        if has_free_provider:
            self._mode = "free_providers"
            logger.info("Initializing AIAnalyzer in FREE MULTI-PROVIDER mode (OpenRouter/Groq/Mistral).")
        else:
            self._mode = "mock"
            logger.info("Falling back to MockAIAnalyzer.")

    @property
    def mode(self) -> str:
        """Current operational mode: 'gemini', 'free_providers', or 'mock'."""
        return self._mode

    def analyze_listing(self, listing: RentalListing) -> MultimodalAnalysis:
        """
        Performs multimodal analysis with cascade:
        Gemini -> Free OpenRouter/Groq/Mistral -> MockAIAnalyzer.
        """
        if self._mode == "gemini" and self._gemini_client is not None:
            try:
                return self._gemini_client.analyze_listing(listing)
            except Exception as e:
                logger.warning(
                    f"Live Gemini analysis failed for listing '{listing.id}' ({type(e).__name__}: {e})."
                )
                if self.free_analyzer.is_available():
                    try:
                        return self.free_analyzer.analyze_listing(listing)
                    except Exception as free_exc:
                        logger.warning(f"Free fallback providers failed for '{listing.id}': {free_exc}")
                if self.fallback_on_error:
                    return self.mock_analyzer.analyze_listing(listing)
                raise

        if self._mode == "free_providers" and self.free_analyzer.is_available():
            try:
                return self.free_analyzer.analyze_listing(listing)
            except Exception as e:
                if self.fallback_on_error:
                    logger.warning(
                        f"Free provider analysis failed for '{listing.id}' ({type(e).__name__}: {e}). Falling back to Mock."
                    )
                    return self.mock_analyzer.analyze_listing(listing)
                raise

        return self.mock_analyzer.analyze_listing(listing)

    def analyze_batch(self, listings: List[RentalListing]) -> List[MultimodalAnalysis]:
        """Processes a batch of listings, returning analysis for each."""
        return [self.analyze_listing(l) for l in listings]
