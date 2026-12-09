"""
Deterministic offline sample listing loader for RentSearch.
Loads and validates offline datasets for Warsaw and Venezia/Mestre without network requests.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

from src.models.listing import RentalListing

logger = logging.getLogger(__name__)

WARSAW_ALIASES = {"warsaw", "warszawa", "pl", "poland"}
VENEZIA_ALIASES = {"venezia", "venice", "mestre", "it", "italy", "venezia (mestre)", "venezia mestre"}


class SampleListingLoader:
    """
    Offline loader for deterministic rental listing sample data.
    Provides schema-validated RentalListing instances for Warsaw and Venezia.
    """

    def __init__(self, data_dir: Optional[Union[str, Path]] = None) -> None:
        """
        Initialize the loader with target data directory.
        If data_dir is not provided, locates the 'data' directory relative to
        current working directory or project root.
        """
        if data_dir is not None:
            self.data_dir = Path(data_dir).resolve()
        else:
            self.data_dir = self._resolve_data_dir()

        self.warsaw_file = self.data_dir / "sample_listings_warsaw.json"
        self.venezia_file = self.data_dir / "sample_listings_venezia.json"

    @staticmethod
    def _resolve_data_dir() -> Path:
        """Find the project's data directory by inspecting known relative paths."""
        candidates = [
            Path.cwd() / "data",
            Path(__file__).resolve().parents[2] / "data",
            Path(__file__).resolve().parent / "data",
        ]
        for candidate in candidates:
            if candidate.is_dir():
                return candidate.resolve()
        # Default fallback to current working directory 'data'
        return (Path.cwd() / "data").resolve()

    def _load_raw_json(self, file_path: Path) -> List[Dict[str, Any]]:
        """Read and parse raw JSON array from disk with error reporting."""
        if not file_path.exists():
            raise FileNotFoundError(
                f"Sample listing dataset not found at expected path: {file_path}. "
                f"Ensure offline sample datasets are generated in the data directory."
            )
        try:
            with open(file_path, "r", encoding="utf-8") as f:
                content = f.read().strip()
                if not content:
                    logger.warning("Sample dataset file is empty: %s", file_path)
                    return []
                data = json.loads(content)
                if not isinstance(data, list):
                    raise ValueError(f"Dataset root must be a JSON array, found {type(data).__name__} in {file_path}")
                return data
        except json.JSONDecodeError as exc:
            logger.error("JSON syntax error in sample dataset %s: %s", file_path, exc)
            raise ValueError(f"Malformed JSON in sample dataset {file_path}: {exc}") from exc

    def _validate_items(self, raw_items: List[Dict[str, Any]]) -> List[RentalListing]:
        """Validate raw dictionaries into RentalListing models, skipping malformed items."""
        valid_listings: List[RentalListing] = []
        for idx, item in enumerate(raw_items):
            try:
                if isinstance(item, dict):
                    if "deal_type" not in item:
                        item["deal_type"] = "rent"
                    if "property_type" not in item:
                        item["property_type"] = "apartment"
                listing = RentalListing.model_validate(item)
                valid_listings.append(listing)
            except Exception as exc:
                item_id = item.get("id", f"index_{idx}") if isinstance(item, dict) else f"index_{idx}"
                logger.warning("Skipping invalid sample listing [%s]: %s", item_id, exc)
        return valid_listings

    def _filter_listings(
        self,
        listings: List[RentalListing],
        deal_type: str = "rent",
        property_type: str = "apartment",
    ) -> List[RentalListing]:
        """Filter listings by deal_type ('rent', 'buy', 'all') and property_type ('apartment', 'house', 'all')."""
        filtered = listings
        if deal_type and deal_type.lower() != "all":
            dt = deal_type.lower().strip()
            filtered = [l for l in filtered if l.deal_type and l.deal_type.lower() == dt]
        if property_type and property_type.lower() != "all":
            pt = property_type.lower().strip()
            filtered = [l for l in filtered if l.property_type and l.property_type.lower() == pt]
        return filtered

    def load_warsaw(
        self,
        limit: Optional[int] = None,
        deal_type: str = "rent",
        property_type: str = "apartment",
    ) -> List[RentalListing]:
        """Load and validate sample listings for Warsaw, Poland, filtered by deal_type and property_type."""
        raw = self._load_raw_json(self.warsaw_file)
        listings = self._validate_items(raw)
        filtered = self._filter_listings(listings, deal_type=deal_type, property_type=property_type)
        if limit is not None and limit > 0:
            return filtered[:limit]
        return filtered

    def load_venezia(
        self,
        limit: Optional[int] = None,
        deal_type: str = "rent",
        property_type: str = "apartment",
    ) -> List[RentalListing]:
        """Load and validate sample listings for Venezia / Mestre, Italy, filtered by deal_type and property_type."""
        raw = self._load_raw_json(self.venezia_file)
        listings = self._validate_items(raw)
        filtered = self._filter_listings(listings, deal_type=deal_type, property_type=property_type)
        if limit is not None and limit > 0:
            return filtered[:limit]
        return filtered

    def load_all(
        self,
        limit: Optional[int] = None,
        deal_type: str = "rent",
        property_type: str = "apartment",
    ) -> List[RentalListing]:
        """Load and validate all sample listings (Warsaw + Venezia combined), filtered by deal_type and property_type."""
        combined = (
            self.load_warsaw(deal_type=deal_type, property_type=property_type)
            + self.load_venezia(deal_type=deal_type, property_type=property_type)
        )
        if limit is not None and limit > 0:
            return combined[:limit]
        return combined

    def fetch_listings(
        self,
        city: str = "all",
        limit: Optional[int] = None,
        deal_type: str = "rent",
        property_type: str = "apartment",
    ) -> List[RentalListing]:
        """
        Unified ingestion interface matching scraper polymorphism.
        Accepts city name or alias ('Warsaw', 'Venezia', 'Mestre', 'all'),
        deal_type ('rent', 'buy', 'all'), and property_type ('apartment', 'house', 'all').
        """
        c_norm = (city or "all").strip().lower()
        if c_norm in WARSAW_ALIASES:
            return self.load_warsaw(limit=limit, deal_type=deal_type, property_type=property_type)
        elif c_norm in VENEZIA_ALIASES:
            return self.load_venezia(limit=limit, deal_type=deal_type, property_type=property_type)
        elif c_norm in ("all", "both", ""):
            return self.load_all(limit=limit, deal_type=deal_type, property_type=property_type)
        else:
            logger.warning("Unknown city '%s' requested for sample loader. Returning all.", city)
            return self.load_all(limit=limit, deal_type=deal_type, property_type=property_type)


def load_sample_listings(
    city: str = "all",
    limit: Optional[int] = None,
    data_dir: Optional[Union[str, Path]] = None,
    deal_type: str = "rent",
    property_type: str = "apartment",
) -> List[RentalListing]:
    """
    Convenience function for loading sample listings.
    Args:
        city: 'Warsaw', 'Venezia', 'Mestre', or 'all'
        limit: Optional maximum number of listings to return
        data_dir: Optional custom data directory
        deal_type: 'rent', 'buy', or 'all'
        property_type: 'apartment', 'house', or 'all'
    Returns:
        List of schema-validated RentalListing instances.
    """
    loader = SampleListingLoader(data_dir=data_dir)
    return loader.fetch_listings(city=city, limit=limit, deal_type=deal_type, property_type=property_type)
