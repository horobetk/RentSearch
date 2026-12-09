"""RentSearch Deduplication Subsystem."""

from src.deduplication.deduplicator import (
    DeduplicationEngine,
    Deduplicator,
    compute_content_fingerprint,
    normalize_url,
    make_composite_id,
    CITY_SYNONYMS,
)

__all__ = [
    "DeduplicationEngine",
    "Deduplicator",
    "compute_content_fingerprint",
    "normalize_url",
    "make_composite_id",
    "CITY_SYNONYMS",
]
