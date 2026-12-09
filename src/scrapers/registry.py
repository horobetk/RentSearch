"""
Extensible Scraper Registry for RentSearch.
Provides a pluggable registry pattern to register, discover, and instantiate
rental listing scrapers dynamically across arbitrary countries, cities, and sources.
"""

from __future__ import annotations

import logging
from typing import Callable, Dict, List, Optional, Type

from src.models.listing import RentalListing
from src.scrapers.base import BaseScraper

logger = logging.getLogger("rentsearch.scrapers.registry")


class ScraperRegistry:
    """Central registry for discovering and instantiating scrapers by country or city."""

    _registry: Dict[str, Dict[str, Type[BaseScraper]]] = {}

    @classmethod
    def register(
        cls, country_code: str, portal_name: str
    ) -> Callable[[Type[BaseScraper]], Type[BaseScraper]]:
        """Decorator to register a scraper class under a country code and portal name."""

        def decorator(scraper_cls: Type[BaseScraper]) -> Type[BaseScraper]:
            norm_country = country_code.strip().lower()
            norm_portal = portal_name.strip().lower()

            if norm_country not in cls._registry:
                cls._registry[norm_country] = {}

            cls._registry[norm_country][norm_portal] = scraper_cls
            logger.debug(
                "Registered scraper '%s' for country '%s' (%s)",
                norm_portal,
                norm_country,
                scraper_cls.__name__,
            )
            return scraper_cls

        return decorator

    @classmethod
    def get_scraper_class(
        cls, country_code: str, portal_name: str
    ) -> Optional[Type[BaseScraper]]:
        """Retrieve a specific registered scraper class."""
        norm_country = country_code.strip().lower()
        norm_portal = portal_name.strip().lower()
        return cls._registry.get(norm_country, {}).get(norm_portal)

    @classmethod
    def get_scrapers_for_country(
        cls,
        country_code: str,
        timeout: int = 15,
        fallback_enabled: bool = False,
    ) -> List[BaseScraper]:
        """Instantiate all registered scrapers for a given country code."""
        norm_country = country_code.strip().lower()
        scraper_classes = cls._registry.get(norm_country, {})
        instances: List[BaseScraper] = []

        for portal_name, s_cls in scraper_classes.items():
            try:
                inst = s_cls(timeout=timeout, fallback_enabled=fallback_enabled)
                instances.append(inst)
            except Exception as e:
                logger.warning(
                    "Failed to instantiate scraper '%s' for country '%s': %s",
                    portal_name,
                    norm_country,
                    e,
                )

        return instances

    @classmethod
    def get_supported_countries(cls) -> List[str]:
        """Return list of all country codes with registered scrapers."""
        return sorted(list(cls._registry.keys()))

    @classmethod
    def get_portals_for_country(cls, country_code: str) -> List[str]:
        """Return list of portal names for a given country."""
        norm_country = country_code.strip().lower()
        return sorted(list(cls._registry.get(norm_country, {}).keys()))

    @classmethod
    def clear(cls) -> None:
        """Reset the registry (primarily for testing purposes)."""
        cls._registry.clear()


# Helper function decorator
register_scraper = ScraperRegistry.register

