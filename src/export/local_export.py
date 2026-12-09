"""
RentSearch Local Storage Export & Serialization
Provides atomic, character-safe CSV (utf-8-sig) and JSON (utf-8, indent=2) export
for enriched rental property listings.
"""

from __future__ import annotations

import csv
import json
import logging
import math
import os
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Union

from src.models.listing import EnrichedListing, RentalListing

logger = logging.getLogger(__name__)

EXPORT_COLUMNS: List[str] = [
    "id",
    "source",
    "country",
    "city",
    "title",
    "url",
    "price_pln",
    "price_eur",
    "effective_price",
    "currency",
    "admin_fee",
    "area_sqm",
    "rooms",
    "latitude",
    "longitude",
    "photos_count",
    "created_at",
    "center_dist_km",
    "center_duration_min",
    "sec_center_dist_km",
    "sec_center_duration_min",
    "supermarket_name",
    "supermarket_walk_min",
    "parks_count",
    "transit_dist_m",
    "hazard_flags",
    "hazard_count",
    "true_monthly_cost",
    "renovation_grade",
    "pet_policy",
    "lease_terms",
    "red_flags",
    "suitability_score",
    "ai_summary",
    "processed_at",
]


def _sanitize_csv_cell(val: Any) -> Any:
    """Neutralizes formula injection triggers (CWE-1236) in CSV cell values."""
    if isinstance(val, str) and val.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + val
    return val


def _clean_non_finite_floats(obj: Any) -> Any:
    """Recursively converts non-finite floats (NaN, Inf, -Inf) to None for RFC 8259 JSON compliance."""
    if isinstance(obj, float):
        if math.isnan(obj) or math.isinf(obj):
            return None
        return obj
    elif isinstance(obj, dict):
        return {k: _clean_non_finite_floats(v) for k, v in obj.items()}
    elif isinstance(obj, list):
        return [_clean_non_finite_floats(item) for item in obj]
    return obj


def prepare_export_rows(listings: Sequence[Any]) -> List[Dict[str, Any]]:
    """Converts a sequence of listings (EnrichedListing, RentalListing, or dict) into standardized 35-column dictionaries."""
    rows: List[Dict[str, Any]] = []
    for item in listings:
        if hasattr(item, "to_export_row"):
            rows.append(item.to_export_row())
        elif isinstance(item, RentalListing):
            rows.append(EnrichedListing(**item.model_dump()).to_export_row())
        elif isinstance(item, dict):
            # If already flattened export row
            if "center_dist_km" in item or "suitability_score" in item:
                rows.append(item)
            else:
                try:
                    rows.append(EnrichedListing(**item).to_export_row())
                except Exception:
                    rows.append(item)
        elif hasattr(item, "model_dump"):
            dumped = item.model_dump()
            try:
                rows.append(EnrichedListing(**dumped).to_export_row())
            except Exception:
                rows.append(dumped)
        else:
            raise TypeError(f"Unsupported listing item type for export: {type(item).__name__}")
    return [_clean_non_finite_floats(row) for row in rows]


def _atomic_replace(tmp_path: Path, target_path: Path, max_retries: int = 5) -> None:
    """Atomically replaces target_path with tmp_path, handling transient file locks on Windows."""
    for attempt in range(max_retries):
        try:
            os.replace(tmp_path, target_path)
            return
        except OSError:
            if attempt < max_retries - 1:
                time.sleep(0.05 * (2 ** attempt))
            else:
                raise


def export_csv(
    listings: Sequence[Any],
    file_path: Union[str, Path] = "data/results.csv",
    fieldnames: Optional[Sequence[str]] = None,
) -> None:
    """
    Exports listings to CSV with utf-8-sig encoding and RFC 4180 compliance.

    - Encoded with 'utf-8-sig' to write UTF-8 BOM, rendering Polish and Italian diacritics cleanly in Excel.
    - Uses newline='' to prevent double carriage returns on Windows.
    - Uses csv.QUOTE_MINIMAL to safely quote multiline text and commas in titles/summaries.
    - Emits EXPORT_COLUMNS header even when listings sequence is empty.
    - Ensures directory creation and atomic replacement via unique temporary sibling file.
    - Neutralizes formula injection characters (CWE-1236: =+\\-@) by prefixing with a single quote.
    """
    target = Path(file_path).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.parent / f"{target.stem}_{uuid.uuid4().hex[:8]}{target.suffix}.tmp"

    cols = list(fieldnames) if fieldnames is not None else EXPORT_COLUMNS
    rows = prepare_export_rows(listings)

    try:
        with open(tmp_path, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(
                f,
                fieldnames=cols,
                restval="",
                extrasaction="ignore",
                quoting=csv.QUOTE_MINIMAL,
            )
            writer.writeheader()
            for row in rows:
                clean_row = {
                    k: ("" if row.get(k) is None else _sanitize_csv_cell(row.get(k)))
                    for k in cols
                }
                writer.writerow(clean_row)
            f.flush()
            os.fsync(f.fileno())

        _atomic_replace(tmp_path, target)
        logger.info("Exported %d listings to CSV: %s", len(rows), target)
    except Exception as e:
        logger.error("Failed to export listings to CSV at %s: %s", target, e)
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def export_json(
    listings: Sequence[Any],
    file_path: Union[str, Path] = "data/results.json",
    indent: int = 2,
    as_rows: bool = True,
) -> None:
    """
    Exports listings to clean indented JSON with UTF-8 encoding.

    - Uses 'utf-8' encoding (RFC 8259, no BOM).
    - Uses indent=2 and ensure_ascii=False for clean, human-readable diacritics.
    - Converts listings to export rows (as_rows=True) or full Pydantic models (as_rows=False).
    - Emits empty list '[]\\n' if listings is empty.
    - Sanitizes non-finite floats (NaN, Inf, -Inf) to None/null conforming to RFC 8259 §6.
    - Ensures directory creation and atomic replacement via unique temporary sibling file.
    """
    target = Path(file_path).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.parent / f"{target.stem}_{uuid.uuid4().hex[:8]}{target.suffix}.tmp"

    if as_rows:
        data = prepare_export_rows(listings)
    else:
        raw_data = [
            item.model_dump(mode="json") if hasattr(item, "model_dump")
            else (item.to_export_row() if hasattr(item, "to_export_row") else item)
            for item in listings
        ]
        data = _clean_non_finite_floats(raw_data)

    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=indent, ensure_ascii=False)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())

        _atomic_replace(tmp_path, target)
        logger.info("Exported %d listings to JSON: %s", len(data), target)
    except Exception as e:
        logger.error("Failed to export listings to JSON at %s: %s", target, e)
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise
