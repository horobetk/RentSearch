"""
Unit and Integration Test Suite: Public Transit Commute Calculation & Enrichment (Milestone 3).
Tests TransitRouter kinematic model, headway waiting, commercial transit velocity,
transfer penalties, pedestrian ingress/egress, boundary conditions, error validation,
and integration with GeoEnricher and GeoEnrichment models.
"""

from __future__ import annotations

import math
import unittest
from typing import Any, Dict, Optional
from unittest.mock import MagicMock

from src.enrichment.geo_enricher import (
    GeoEnricher,
    calculate_transit_commute,
    enrich_listing,
)
from src.enrichment.geo_utils import (
    MESTRE_FERRETTO,
    VENICE_PIAZZALE_ROMA,
    WARSAW_PKIN,
)
from src.enrichment.spatial_cache import SpatialCache
from src.enrichment.transit_router import (
    TransitRouter,
    get_default_transit_router,
    validate_wgs84_coordinates,
)
from src.models.listing import EnrichedListing, GeoEnrichment, RentalListing


class TestTransitRouterKinematics(unittest.TestCase):
    """Hermetic unit tests for TransitRouter multimodal kinematic model."""

    def setUp(self) -> None:
        self.router = TransitRouter()

    def test_zero_distance_commute(self) -> None:
        """Origin == Destination exactly returns 0.0 duration and 0.0 distance."""
        res = self.router.calculate_commute(52.2318, 21.0060, 52.2318, 21.0060)
        self.assertEqual(res["transit_duration_min"], 0.0)
        self.assertEqual(res["transit_distance_km"], 0.0)
        self.assertEqual(res["driving_duration_min"], 0.0)
        self.assertEqual(res["driving_distance_km"], 0.0)

    def test_sub_meter_distance_commute(self) -> None:
        """Extremely close coordinates (< 1 meter apart) return 0.0."""
        # 0.000001 deg latitude is ~0.11 meters
        res = self.router.calculate_commute(52.231800, 21.006000, 52.231801, 21.006000)
        self.assertEqual(res["transit_duration_min"], 0.0)
        self.assertEqual(res["transit_distance_km"], 0.0)
        self.assertEqual(res["driving_duration_min"], 0.0)
        self.assertEqual(res["driving_distance_km"], 0.0)

    def test_short_trip_walking_fallback(self) -> None:
        """Distance < 800m falls back to pure walking time without waiting penalty or vehicle segment."""
        # Distance ~350 meters
        origin_lat, origin_lon = 52.2318, 21.0060  # PKiN
        dest_lat, dest_lon = 52.2288, 21.0028      # Warsaw Centralna (~395m)
        res = self.router.calculate_commute(origin_lat, origin_lon, dest_lat, dest_lon)

        self.assertGreater(res["transit_duration_min"], 0.0)
        # 395m straight * 1.20 = 474m walking / (5.0 km/h / 60) = ~5.7 min
        self.assertLess(res["transit_duration_min"], 10.0)
        self.assertGreater(res["transit_distance_km"], 0.2)
        self.assertLess(res["transit_distance_km"], 0.8)
        self.assertGreater(res["driving_duration_min"], 0.0)
        self.assertGreater(res["driving_distance_km"], 0.0)

    def test_warsaw_commute_mokotow_to_pkin(self) -> None:
        """Warsaw: Mokotów (Mordor) to Pałac Kultury i Nauki (PKiN) commute."""
        # Mordor / Galeria Mokotów: (52.1812, 21.0019) -> PKiN: (52.2318, 21.0060)
        # Straight distance ~5.6 km, road/transit distance ~7.3 km
        res = self.router.calculate_commute(
            origin_lat=52.1812,
            origin_lon=21.0019,
            dest_lat=52.2318,
            dest_lon=21.0060,
            transit_distance_m=200.0,
        )

        self.assertIn("transit_duration_min", res)
        self.assertIn("transit_distance_km", res)
        self.assertIn("driving_duration_min", res)
        self.assertIn("driving_distance_km", res)

        # Realistic transit duration from Mokotów to Center: 25 to 45 minutes
        self.assertGreaterEqual(res["transit_duration_min"], 20.0)
        self.assertLessEqual(res["transit_duration_min"], 50.0)

        # Realistic driving duration: 10 to 20 minutes
        self.assertGreaterEqual(res["driving_duration_min"], 8.0)
        self.assertLessEqual(res["driving_duration_min"], 25.0)

        # Distance ~7.3 km
        self.assertGreaterEqual(res["transit_distance_km"], 6.0)
        self.assertLessEqual(res["transit_distance_km"], 9.0)
        self.assertGreaterEqual(res["driving_distance_km"], 6.0)
        self.assertLessEqual(res["driving_distance_km"], 9.0)

    def test_venice_mestre_to_piazzale_roma(self) -> None:
        """Venice: Piazza Ferretto (Mestre) to Piazzale Roma (Venice entrance) commute."""
        # Piazza Ferretto: (45.4938, 12.2412) -> Piazzale Roma: (45.4380, 12.3189)
        # Straight line ~8.6 km, network distance ~11.2 km
        res = self.router.calculate_commute(
            origin_lat=45.4938,
            origin_lon=12.2412,
            dest_lat=45.4380,
            dest_lon=12.3189,
            transit_distance_m=150.0,
        )

        # Commercial transit speed should use rail/metro/bridge lane (36 km/h)
        # Transfer penalty should apply (> 7 km network distance)
        self.assertGreaterEqual(res["transit_duration_min"], 20.0)
        self.assertLessEqual(res["transit_duration_min"], 45.0)

        # Driving ~11.2 km / 35 km/h = ~19 min
        self.assertGreaterEqual(res["driving_duration_min"], 12.0)
        self.assertLessEqual(res["driving_duration_min"], 28.0)

        self.assertGreaterEqual(res["transit_distance_km"], 9.0)
        self.assertLessEqual(res["transit_distance_km"], 14.0)

    def test_missing_transit_distance_uses_sensible_default(self) -> None:
        """When transit_distance_m is None, router uses default 500m ingress without error."""
        res_default = self.router.calculate_commute(52.1812, 21.0019, 52.2318, 21.0060, transit_distance_m=None)
        res_short = self.router.calculate_commute(52.1812, 21.0019, 52.2318, 21.0060, transit_distance_m=100.0)

        self.assertIsInstance(res_default["transit_duration_min"], float)
        # 500m walk takes longer than 100m walk
        self.assertGreater(res_default["transit_duration_min"], res_short["transit_duration_min"])

    def test_high_transit_distance_commute(self) -> None:
        """Long commute (~25 km from outer suburb) scales properly with rail speed and transfers."""
        # Piaseczno (~52.0750, 21.0250) to Warsaw North (~52.3000, 21.0250) ~25 km straight
        res = self.router.calculate_commute(52.0750, 21.0250, 52.3000, 21.0250, transit_distance_m=400.0)

        self.assertGreater(res["transit_duration_min"], 50.0)
        self.assertGreater(res["transit_distance_km"], 25.0)
        self.assertGreater(res["driving_duration_min"], 35.0)

    def test_custom_coordinates(self) -> None:
        """Custom coordinates (Ursynów to Rondo Daszyńskiego) compute accurately."""
        # Ursynów: (52.1415, 21.0448), Rondo Daszyńskiego: (52.2298, 20.9845) ~10.5 km
        res = self.router.calculate_commute(52.1415, 21.0448, 52.2298, 20.9845, transit_distance_m=250.0)
        self.assertGreater(res["transit_duration_min"], 25.0)
        self.assertGreater(res["driving_duration_min"], 15.0)


class TestTransitRouterValidation(unittest.TestCase):
    """Test boundary checking, numeric integrity, and exception handling."""

    def setUp(self) -> None:
        self.router = TransitRouter()

    def test_invalid_latitudes_raise_value_error(self) -> None:
        """Latitudes < -90 or > 90 raise ValueError."""
        with self.assertRaises(ValueError):
            self.router.calculate_commute(95.0, 21.0, 52.0, 21.0)
        with self.assertRaises(ValueError):
            self.router.calculate_commute(-91.0, 21.0, 52.0, 21.0)
        with self.assertRaises(ValueError):
            self.router.calculate_commute(52.0, 21.0, 91.0, 21.0)

    def test_invalid_longitudes_raise_value_error(self) -> None:
        """Longitudes < -180 or > 180 raise ValueError."""
        with self.assertRaises(ValueError):
            self.router.calculate_commute(52.0, 185.0, 52.0, 21.0)
        with self.assertRaises(ValueError):
            self.router.calculate_commute(52.0, -181.0, 52.0, 21.0)
        with self.assertRaises(ValueError):
            self.router.calculate_commute(52.0, 21.0, 52.0, -190.0)

    def test_nan_and_inf_coordinates_raise_value_error(self) -> None:
        """NaN or Infinity coordinates raise ValueError."""
        with self.assertRaises(ValueError):
            self.router.calculate_commute(float("nan"), 21.0, 52.0, 21.0)
        with self.assertRaises(ValueError):
            self.router.calculate_commute(52.0, float("inf"), 52.0, 21.0)
        with self.assertRaises(ValueError):
            self.router.calculate_commute(52.0, 21.0, float("-inf"), 21.0)

    def test_negative_transit_distance_raises_value_error(self) -> None:
        """Negative transit distance raises ValueError."""
        with self.assertRaises(ValueError):
            self.router.calculate_commute(52.2, 21.0, 52.3, 21.1, transit_distance_m=-100.0)

    def test_singleton_getter(self) -> None:
        """get_default_transit_router returns singleton TransitRouter."""
        r1 = get_default_transit_router()
        r2 = get_default_transit_router()
        self.assertIs(r1, r2)
        self.assertIsInstance(r1, TransitRouter)


class TestTransitRouterOSRMIntegration(unittest.TestCase):
    """Test interaction with optional OSRM client for driving routes."""

    def test_osrm_client_route_method_used_when_available(self) -> None:
        """When OSRMClient with route() is present, driving metrics use it."""
        mock_osrm = MagicMock()
        mock_route = MagicMock()
        mock_route.distance_km = 8.5
        mock_route.duration_min = 14.2
        mock_osrm.route.return_value = mock_route

        router = TransitRouter(osrm_client=mock_osrm)
        res = router.calculate_commute(52.1812, 21.0019, 52.2318, 21.0060)

        self.assertEqual(res["driving_distance_km"], 8.5)
        self.assertEqual(res["driving_duration_min"], 14.2)
        mock_osrm.route.assert_called_once()

    def test_osrm_failure_falls_back_to_kinematic(self) -> None:
        """When OSRMClient raises an exception, router gracefully falls back to kinematic driving."""
        mock_osrm = MagicMock()
        mock_osrm.route.side_effect = RuntimeError("Network timeout")

        router = TransitRouter(osrm_client=mock_osrm)
        res = router.calculate_commute(52.1812, 21.0019, 52.2318, 21.0060)

        self.assertGreater(res["driving_duration_min"], 0.0)
        self.assertGreater(res["driving_distance_km"], 0.0)


class TestGeoEnricherIntegration(unittest.TestCase):
    """Integration tests verifying GeoEnricher and GeoEnrichment populate transit_duration_min."""

    def setUp(self) -> None:
        self.cache = SpatialCache(db_path=":memory:")
        self.enricher = GeoEnricher(cache=self.cache, offline_mode=True)

    def _create_sample_listing(
        self,
        country: str = "Poland",
        city: str = "Warsaw",
        lat: float = 52.1812,
        lon: float = 21.0019,
    ) -> RentalListing:
        is_pl = country.lower() == "poland"
        return RentalListing(
            id="test_tr_01",
            source="otodom" if is_pl else "immobiliare",
            country=country,
            city=city,
            title="Apartment for Transit Test",
            url="https://example.com/transit_test",
            price_pln=4000.0 if is_pl else None,
            price_eur=1000.0 if not is_pl else None,
            admin_fee=500.0 if is_pl else 100.0,
            area_sqm=50.0,
            rooms=2,
            latitude=lat,
            longitude=lon,
            description="Lokalizacja blisko metra i tramwaju",
            photos=["https://example.com/p1.jpg"],
        )

    def test_geo_enricher_populates_transit_duration_min(self) -> None:
        """enrich_listing populates transit_duration_min with a positive float."""
        listing = self._create_sample_listing()
        geo = self.enricher.enrich_listing(listing)

        self.assertIsNotNone(geo.transit_duration_min)
        self.assertIsInstance(geo.transit_duration_min, float)
        self.assertGreater(geo.transit_duration_min, 0.0)
        self.assertGreater(geo.city_center_duration_min, 0.0)

    def test_geo_enricher_custom_destination(self) -> None:
        """enrich_listing accepts custom dest_lat and dest_lon coordinates."""
        listing = self._create_sample_listing(lat=52.1415, lon=21.0448)  # Ursynów
        # Route to Rondo Daszyńskiego instead of default PKiN
        custom_lat, custom_lon = 52.2298, 20.9845
        geo = self.enricher.enrich_listing(listing, dest_lat=custom_lat, dest_lon=custom_lon)

        self.assertIsNotNone(geo.transit_duration_min)
        self.assertGreater(geo.transit_duration_min, 20.0)

    def test_calculate_transit_commute_method(self) -> None:
        """GeoEnricher.calculate_transit_commute provides direct functional access."""
        res = self.enricher.calculate_transit_commute(
            origin_lat=52.1812,
            origin_lon=21.0019,
            country="Poland",
            city="Warsaw",
        )
        self.assertIn("transit_duration_min", res)
        self.assertIn("driving_duration_min", res)
        self.assertGreater(res["transit_duration_min"], 0.0)

    def test_to_export_row_accesses_transit_duration(self) -> None:
        """EnrichedListing.to_export_row provides seamless access to transit_duration_min."""
        listing = self._create_sample_listing()
        geo = self.enricher.enrich_listing(listing)
        enriched = EnrichedListing(**listing.model_dump(), geo=geo)

        # Standard 35-column export row preserves compatibility while providing access
        row = enriched.to_export_row()
        self.assertEqual(len(row), 35)
        self.assertIn("transit_duration_min", row)
        self.assertEqual(row["transit_duration_min"], geo.transit_duration_min)
        self.assertEqual(row.get("transit_duration_min"), geo.transit_duration_min)

        # Explicit export with transit duration includes 36 columns
        row_36 = enriched.to_export_row(include_transit_duration=True)
        self.assertEqual(len(row_36), 36)
        self.assertIn("transit_duration_min", row_36.keys())
        self.assertEqual(row_36["transit_duration_min"], geo.transit_duration_min)

    def test_enrich_listings_batch(self) -> None:
        """enrich_listings preserves order and populates transit durations across multiple listings."""
        listings = [
            self._create_sample_listing(country="Poland", city="Warsaw", lat=52.1812, lon=21.0019),
            self._create_sample_listing(country="Italy", city="Venezia", lat=45.4850, lon=12.2350),
        ]
        enriched_list = self.enricher.enrich_listings(listings)
        self.assertEqual(len(enriched_list), 2)
        for item in enriched_list:
            self.assertIsNotNone(item.geo)
            self.assertIsNotNone(item.geo.transit_duration_min)
            self.assertGreater(item.geo.transit_duration_min, 0.0)


if __name__ == "__main__":
    unittest.main()
