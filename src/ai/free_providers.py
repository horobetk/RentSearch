"""
Free Multi-Provider Vision/Text Fallback Analyzer for RentSearch.
Supports OpenAI-compatible free-tier endpoints with zero extra SDK dependencies:
  1. OpenRouter Free Router (OPENROUTER_API_KEY) — model: openrouter/free (supports Vision)
  2. GroqCloud Free Tier (GROQ_API_KEY) — model: meta-llama/llama-4-scout-17b-16e-instruct -> llama-3.3-70b-versatile
  3. Mistral La Plateforme Free Tier (MISTRAL_API_KEY) — model: pixtral-12b-2409 -> mistral-small-latest
"""

from __future__ import annotations

import base64
import logging
import os
from typing import Any, Dict, List, Optional, Tuple

import requests

from src.ai.gemini_analyzer import (
    SYSTEM_PROMPT,
    build_listing_prompt,
    parse_gemini_analysis_response,
)
from src.ai.image_handler import ImageHandler
from src.models.listing import MultimodalAnalysis, RentalListing

logger = logging.getLogger("rentsearch.ai.free_providers")

DEFAULT_TIMEOUT_SEC = 25.0


class FreeMultiProviderAnalyzer:
    """Fallback AI analyzer chaining OpenRouter Free, Groq, and Mistral Free Tier."""

    def __init__(
        self,
        image_handler: Optional[ImageHandler] = None,
        timeout: float = DEFAULT_TIMEOUT_SEC,
        session: Optional[requests.Session] = None,
    ) -> None:
        self.image_handler = image_handler or ImageHandler(max_images=2)
        self.timeout = timeout
        self._session = session or requests.Session()

    def configured_providers(self) -> List[Dict[str, Any]]:
        """Returns configured providers in fallback priority order."""
        providers: List[Dict[str, Any]] = []

        openrouter_key = os.getenv("OPENROUTER_API_KEY", "").strip()
        if openrouter_key:
            providers.append(
                {
                    "name": "openrouter",
                    "url": "https://openrouter.ai/api/v1/chat/completions",
                    "api_key": openrouter_key,
                    "vision_model": os.getenv("OPENROUTER_MODEL", "openrouter/free").strip() or "openrouter/free",
                    "text_model": os.getenv("OPENROUTER_MODEL", "openrouter/free").strip() or "openrouter/free",
                    "headers": {
                        "HTTP-Referer": os.getenv("TELEGRAM_WEBAPP_URL", "https://github.com/horobetk/RentSearch"),
                        "X-Title": "RentSearch",
                    },
                }
            )

        groq_key = os.getenv("GROQ_API_KEY", "").strip()
        if groq_key:
            providers.append(
                {
                    "name": "groq",
                    "url": "https://api.groq.com/openai/v1/chat/completions",
                    "api_key": groq_key,
                    "vision_model": os.getenv("GROQ_VISION_MODEL", "meta-llama/llama-4-scout-17b-16e-instruct").strip(),
                    "text_model": os.getenv("GROQ_TEXT_MODEL", "llama-3.3-70b-versatile").strip(),
                    "headers": {},
                }
            )

        mistral_key = os.getenv("MISTRAL_API_KEY", "").strip()
        if mistral_key:
            providers.append(
                {
                    "name": "mistral",
                    "url": "https://api.mistral.ai/v1/chat/completions",
                    "api_key": mistral_key,
                    "vision_model": os.getenv("MISTRAL_VISION_MODEL", "pixtral-12b-2409").strip(),
                    "text_model": os.getenv("MISTRAL_TEXT_MODEL", "mistral-small-latest").strip(),
                    "headers": {},
                }
            )

        return providers

    def is_available(self) -> bool:
        """Returns True if at least one free-tier provider API key is configured."""
        return len(self.configured_providers()) > 0

    def _call_chat_completion(
        self,
        provider: Dict[str, Any],
        model: str,
        prompt_text: str,
        encoded_images: List[Tuple[bytes, str]],
    ) -> str:
        """Calls an OpenAI-compatible /chat/completions endpoint and returns assistant message text."""
        if encoded_images:
            user_content: Any = [{"type": "text", "text": prompt_text}]
            for img_bytes, mime in encoded_images:
                b64 = base64.b64encode(img_bytes).decode("ascii")
                user_content.append(
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:{mime};base64,{b64}"},
                    }
                )
        else:
            user_content = prompt_text

        headers = {
            "Authorization": f"Bearer {provider['api_key']}",
            "Content-Type": "application/json",
            **provider.get("headers", {}),
        }
        payload = {
            "model": model,
            "temperature": 0.2,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user_content},
            ],
        }

        resp = self._session.post(provider["url"], headers=headers, json=payload, timeout=self.timeout)
        if not resp.ok:
            raise RuntimeError(f"{provider['name']} ({model}) HTTP {resp.status_code}: {resp.text[:250]}")

        body = resp.json()
        choices = body.get("choices") or []
        if not choices:
            raise ValueError(f"{provider['name']} returned empty choices.")
        content = choices[0].get("message", {}).get("content", "")
        if not content:
            raise ValueError(f"{provider['name']} returned empty message content.")
        return str(content)

    def analyze_listing(self, listing: RentalListing) -> MultimodalAnalysis:
        """Attempts multimodal analysis across configured free providers until one succeeds."""
        providers = self.configured_providers()
        if not providers:
            raise RuntimeError("No free fallback providers configured (OPENROUTER_API_KEY / GROQ_API_KEY / MISTRAL_API_KEY).")

        prompt_text = build_listing_prompt(listing)
        processed_imgs = self.image_handler.process_photos(listing.photos or [])

        last_err: Optional[Exception] = None
        for provider in providers:
            # 1. Try multimodal Vision call when photos exist
            if processed_imgs and provider.get("vision_model"):
                try:
                    raw_text = self._call_chat_completion(
                        provider,
                        provider["vision_model"],
                        prompt_text,
                        processed_imgs,
                    )
                    logger.info("Analyzed listing %s via free Vision provider '%s'.", listing.id, provider["name"])
                    return parse_gemini_analysis_response(raw_text, listing)
                except Exception as exc:
                    last_err = exc
                    err_low = str(exc).lower()
                    same_model = provider.get("vision_model") == provider.get("text_model")
                    is_hard_limit = any(tok in err_low for tok in ("401", "403", "429", "timed out", "timeout"))
                    if same_model and is_hard_limit:
                        logger.warning("Free Vision provider '%s' failed (%s); skipping identical text model.", provider["name"], exc)
                        continue
                    logger.warning("Free Vision provider '%s' failed (%s); trying text fallback.", provider["name"], exc)

            # 2. Try text-only fallback on same provider
            try:
                raw_text = self._call_chat_completion(
                    provider,
                    provider["text_model"],
                    prompt_text,
                    [],
                )
                logger.info("Analyzed listing %s via free text provider '%s'.", listing.id, provider["name"])
                return parse_gemini_analysis_response(raw_text, listing)
            except Exception as exc:
                last_err = exc
                logger.warning("Free provider '%s' failed: %s", provider["name"], exc)

        raise RuntimeError(f"All configured free AI providers failed. Last error: {last_err}")
