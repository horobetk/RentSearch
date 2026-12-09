"""RentSearch Scrapers and Ingestion Subsystem with Pluggable Registry."""

from src.scrapers.base import (
    BaseScraper,
    ModernBrowserSSLAdapter,
    CIPHER_SUITE,
    ScraperException,
    ScraperBlockedException,
    DESKTOP_USER_AGENTS,
    CHALLENGE_SIGNATURES,
)
from src.scrapers.registry import ScraperRegistry, register_scraper
from src.scrapers.sample_loader import SampleListingLoader, load_sample_listings
from src.scrapers.otodom import OtodomScraper, WARSAW_DISTRICT_COORDS, WARSAW_DEFAULT_CENTER
from src.scrapers.olx import OlxScraper, OLXScraper
from src.scrapers.subito import SubitoScraper
from src.scrapers.immobiliare import (
    ImmobiliareScraper,
    VENEZIA_MESTRE_COORDS,
    VENEZIA_DEFAULT_CENTER,
    MESTRE_DEFAULT_CENTER,
)
from src.scrapers.idealista import IdealistaScraper

# Register scrapers into central registry for Poland
ScraperRegistry.register("pl", "otodom")(OtodomScraper)
ScraperRegistry.register("pl", "olx")(OlxScraper)

# Register scrapers into central registry for Italy
ScraperRegistry.register("it", "subito")(SubitoScraper)
ScraperRegistry.register("it", "immobiliare")(ImmobiliareScraper)
ScraperRegistry.register("it", "idealista")(IdealistaScraper)

__all__ = [
    "BaseScraper",
    "ModernBrowserSSLAdapter",
    "CIPHER_SUITE",
    "ScraperException",
    "ScraperBlockedException",
    "DESKTOP_USER_AGENTS",
    "CHALLENGE_SIGNATURES",
    "ScraperRegistry",
    "register_scraper",
    "SampleListingLoader",
    "load_sample_listings",
    "OtodomScraper",
    "WARSAW_DISTRICT_COORDS",
    "WARSAW_DEFAULT_CENTER",
    "OlxScraper",
    "OLXScraper",
    "SubitoScraper",
    "ImmobiliareScraper",
    "VENEZIA_MESTRE_COORDS",
    "VENEZIA_DEFAULT_CENTER",
    "MESTRE_DEFAULT_CENTER",
    "IdealistaScraper",
]
