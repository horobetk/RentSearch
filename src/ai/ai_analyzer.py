"""
Unified AI Analyzer facade for RentSearch.
Transparently routes between Google Gemini Flash and MockAIAnalyzer with
automatic fallback on quota exhaustion, network issues, or missing API keys.
"""

from __future__ import annotations

import logging
import os
from typing import List, Optional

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
    Switches between live Gemini Flash and deterministic MockAIAnalyzer based on:
    - `mock=True` parameter
    - `MOCK_AI=true` environment variable
    - Missing or placeholder `GEMINI_API_KEY`
    - Live Gemini runtime exceptions (automatic fallback)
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

        # 1. Check mock triggers
        env_mock = os.getenv("MOCK_AI", "").strip().lower() in ("true", "1", "yes")
        resolved_key = (api_key or os.getenv("GEMINI_API_KEY", "")).strip()
        is_placeholder_key = resolved_key.lower() in PLACEHOLDER_KEYS

        if mock is True or env_mock or is_placeholder_key:
            logger.info("Initializing AIAnalyzer in MOCK mode (offline deterministic engine).")
            self._mode = "mock"
            self._gemini_client = None
        else:
            # 2. Attempt live Gemini initialization
            try:
                from src.ai.gemini_analyzer import GeminiAnalyzer

                self._gemini_client = GeminiAnalyzer(
                    api_key=resolved_key,
                    model_name=model_name or os.getenv("GEMINI_MODEL", "gemini-3.5-flash"),
                    image_handler=self.image_handler,
                )
                self._mode = "gemini"
                logger.info("Initializing AIAnalyzer in LIVE GEMINI mode.")
            except (ImportError, Exception) as e:
                logger.warning(
                    f"Unable to initialize GeminiAnalyzer ({type(e).__name__}: {e}). "
                    "Falling back to MockAIAnalyzer."
                )
                self._gemini_client = None
                self._mode = "mock"

    @property
    def mode(self) -> str:
        """Current operational mode: 'gemini' or 'mock'."""
        return self._mode

    def analyze_listing(self, listing: RentalListing) -> MultimodalAnalysis:
        """
        Performs multimodal analysis for a single listing with graceful fallback.
        """
        if self._mode == "gemini" and self._gemini_client is not None:
            try:
                return self._gemini_client.analyze_listing(listing)
            except Exception as e:
                if self.fallback_on_error:
                    logger.warning(
                        f"Live Gemini analysis failed for listing '{listing.id}' ({type(e).__name__}: {e}). "
                        "Gracefully falling back to MockAIAnalyzer."
                    )
                    return self.mock_analyzer.analyze_listing(listing)
                raise

        # Offline deterministic mock
        return self.mock_analyzer.analyze_listing(listing)

    def analyze_batch(self, listings: List[RentalListing]) -> List[MultimodalAnalysis]:
        """Processes a batch of listings, returning analysis for each."""
        return [self.analyze_listing(l) for l in listings]
