"""
Unified Tier 5 Adversarial Test Suite for RentSearch.
Combines Domain 1 (Storage, Deduplication, Kinematic Transit, Geo-Enrichment, Models)
and Domain 2 (Bot Daemon, Bot Client, MiniApp Server, WebApp, Storage Concurrency).
"""

from __future__ import annotations

import unittest

# Domain 1 Test Classes
from tests.test_tier5_adversarial_domain1 import (
    TestTier5DeduplicatorAdversarial,
    TestTier5GeoEnricherAdversarial,
    TestTier5ListingDatabaseAdversarial,
    TestTier5ListingModelAdversarial,
    TestTier5TransitRouterAdversarial,
)

# Domain 2 Test Classes
from tests.test_tier5_domain2_adversarial import (
    TestTier5AdversarialCallbacks,
    TestTier5AdversarialMiniAppServer,
    TestTier5AdversarialOnboarding,
    TestTier5AdversarialTruncationAndFormatting,
    TestTier5AdversarialWebAppDataAndStorage,
)

__all__ = [
    "TestTier5ListingDatabaseAdversarial",
    "TestTier5DeduplicatorAdversarial",
    "TestTier5TransitRouterAdversarial",
    "TestTier5GeoEnricherAdversarial",
    "TestTier5ListingModelAdversarial",
    "TestTier5AdversarialCallbacks",
    "TestTier5AdversarialOnboarding",
    "TestTier5AdversarialTruncationAndFormatting",
    "TestTier5AdversarialMiniAppServer",
    "TestTier5AdversarialWebAppDataAndStorage",
]

if __name__ == "__main__":
    unittest.main()
