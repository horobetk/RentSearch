"""
Telegram Dispatcher for RentSearch.
Filters enriched listings by qualification criteria (suitability score, hazards)
and dispatches rich cards to the configured Telegram chat.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Sequence

from src.models.listing import EnrichedListing
from src.telegram.bot_client import TelegramBotClient

logger = logging.getLogger("rentsearch.telegram.dispatcher")


class TelegramDispatcher:
    """Dispatches qualified listings to Telegram."""

    def __init__(
        self,
        bot_client: Optional[TelegramBotClient] = None,
        min_score: int = 60,
    ) -> None:
        self.client = bot_client or TelegramBotClient()
        self.min_score = min_score

    def dispatch(
        self,
        listings: Sequence[EnrichedListing],
        min_score: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        Dispatches all qualified listings to Telegram.
        Returns execution statistics.
        """
        threshold = self.min_score if min_score is None else min_score
        sent_count = 0
        skipped_count = 0
        errors: List[str] = []

        for listing in listings:
            score = (
                (listing.ai.suitability_score if getattr(listing, "ai", None) else None)
                or (listing.to_export_row().get("suitability_score") if hasattr(listing, "to_export_row") else None)
                or getattr(listing, "suitability_score", 0)
                or 0
            )
            if score < threshold:
                logger.debug(
                    "Skipping listing '%s' for Telegram (score %d < %d)",
                    listing.id,
                    score,
                    threshold,
                )
                skipped_count += 1
                continue

            try:
                res = self.client.send_listing_card(listing)
                if res.get("ok"):
                    sent_count += 1
                    logger.info(
                        "Dispatched listing '%s' to Telegram (score %d)",
                        listing.id,
                        score,
                    )
                else:
                    err = res.get("error", "Unknown Telegram error")
                    errors.append(f"Listing {listing.id}: {err}")
            except Exception as e:
                logger.warning("Exception dispatching listing '%s': %s", listing.id, e)
                errors.append(f"Listing {listing.id}: {e}")

        return {
            "status": "success" if not errors else "partial",
            "total_evaluated": len(listings),
            "dispatched": sent_count,
            "skipped_below_score": skipped_count,
            "errors": errors,
        }
