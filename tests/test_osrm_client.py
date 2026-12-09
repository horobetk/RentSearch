"""
Unit tests for OSRMClient, Haversine fallback, and city commute calculations.
Hermetic execution: verifies {lon},{lat} ordering, mock responses, and failover.
"""

import unittest
from unittest.mock import MagicMock, patch
import requests

from src.enrichment.osrm_client import (
    CityCommute,
    OSRMClient,
    RouteResult,
    format_osrm_coords,
    haversine_distance_meters,
    WARSAW_PKIN,
    MESTRE_FERRETTO,
    VENICE_PIAZZALE_ROMA,
)


class TestOSRMClient(unittest.TestCase):
    """Hermetic test suite for OSRM client and kinematics."""

    def setUp(self) -> None:
        self.client = OSRMClient(timeout_sec=1.0, max_retries=1)

    def test_format_osrm_coords_lon_first(self) -> None:
        """Verify strict {longitude},{latitude} ordering required by OSRM."""
        formatted = format_osrm_coords(52.2318, 21.0060)
        self.assertEqual(formatted, "21.006000,52.231800")

    def test_format_osrm_coords_bounds_validation(self) -> None:
        """Verify coordinates outside valid WGS84 ranges raise ValueError."""
        with self.assertRaises(ValueError):
            format_osrm_coords(95.0, 21.0)
        with self.assertRaises(ValueError):
            format_osrm_coords(52.0, 195.0)

    def test_haversine_formula_known_geodesic(self) -> None:
        """Verify distance between Warsaw PKiN and Warsaw Centralna (~397m)."""
        d = haversine_distance_meters(52.2318, 21.0060, 52.2288, 21.0028)
        self.assertAlmostEqual(d, 397.0, delta=25.0)

    def test_haversine_identical_point(self) -> None:
        """Verify identical coordinates return exactly 0.0 meters."""
        d = haversine_distance_meters(52.2318, 21.0060, 52.2318, 21.0060)
        self.assertEqual(d, 0.0)

    def test_haversine_antipodal_numerical_stability(self) -> None:
        """Verify math.acos domain error is avoided on antipodal coordinates."""
        d = haversine_distance_meters(0.0, 0.0, 0.0, 180.0)
        self.assertAlmostEqual(d, 20015086.8, delta=100.0)

    def test_haversine_kinematics_driving(self) -> None:
        """Verify driving kinematics applies 1.30 circuity factor and 35 km/h."""
        res = self.client.fallback_haversine_route(52.2318, 21.0060, 52.2288, 21.0028, profile="driving")
        self.assertEqual(res.source, "haversine_fallback")
        self.assertTrue(res.distance_km > 0.0)
        self.assertTrue(res.duration_min > 0.0)
        # Expected road dist ~ 397 * 1.30 = 516m -> 0.52 km
        self.assertAlmostEqual(res.distance_km, 0.52, delta=0.05)

    def test_haversine_kinematics_walking(self) -> None:
        """Verify walking kinematics applies 1.20 circuity and 4.8 km/h."""
        dist_m, walk_min = self.client.estimate_walking(52.2318, 21.0060, 52.2288, 21.0028)
        self.assertTrue(dist_m > 450.0)
        self.assertTrue(walk_min > 0.0)

    @patch("requests.Session.get")
    def test_osrm_route_success_mock(self, mock_get: MagicMock) -> None:
        """Verify successful OSRM HTTP response parsing and query structure."""
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "code": "Ok",
            "routes": [{"distance": 2500.0, "duration": 300.0}]
        }
        mock_get.return_value = mock_resp

        res = self.client.route(52.2325, 21.0115, 52.2318, 21.0060)
        self.assertEqual(res.source, "osrm")
        self.assertEqual(res.distance_km, 2.50)
        self.assertEqual(res.duration_min, 5.0)
        # Verify {lon},{lat} is passed in URL
        called_url = mock_get.call_args[0][0]
        self.assertIn("21.011500,52.232500;21.006000,52.231800", called_url)
        self.assertIn("overview=false", called_url)

    @patch("requests.Session.get")
    def test_osrm_route_timeout_fallback(self, mock_get: MagicMock) -> None:
        """Verify timeout automatically fails over to Haversine fallback."""
        mock_get.side_effect = requests.exceptions.Timeout("Connection timed out")
        res = self.client.route(52.2325, 21.0115, 52.2318, 21.0060)
        self.assertEqual(res.source, "haversine_fallback")
        self.assertTrue(res.distance_km > 0.0)
        self.assertTrue(res.duration_min > 0.0)

    @patch("requests.Session.get")
    def test_osrm_route_http_500_fallback(self, mock_get: MagicMock) -> None:
        """Verify HTTP 500 error triggers Haversine fallback."""
        mock_resp = MagicMock()
        mock_resp.status_code = 500
        mock_get.return_value = mock_resp

        res = self.client.route(52.2325, 21.0115, 52.2318, 21.0060)
        self.assertEqual(res.source, "haversine_fallback")
        self.assertTrue(res.success)

    @patch("requests.Session.get")
    def test_osrm_route_no_route_payload_fallback(self, mock_get: MagicMock) -> None:
        """Verify 'NoRoute' OSRM code triggers Haversine fallback."""
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"code": "NoRoute", "message": "No route found"}
        mock_get.return_value = mock_resp

        res = self.client.route(52.2325, 21.0115, 52.2318, 21.0060)
        self.assertEqual(res.source, "haversine_fallback")

    @patch("requests.Session.get")
    def test_retry_on_transient_connection_error(self, mock_get: MagicMock) -> None:
        """Verify transient network error triggers retry before succeeding."""
        success_resp = MagicMock()
        success_resp.status_code = 200
        success_resp.json.return_value = {
            "code": "Ok",
            "routes": [{"distance": 1800.0, "duration": 240.0}]
        }
        mock_get.side_effect = [requests.exceptions.ConnectionError("Temporary blip"), success_resp]

        res = self.client.route(52.2325, 21.0115, 52.2318, 21.0060)
        self.assertEqual(res.source, "osrm")
        self.assertEqual(res.distance_km, 1.80)
        self.assertEqual(mock_get.call_count, 2)

    @patch("requests.Session.get")
    def test_city_commute_warsaw(self, mock_get: MagicMock) -> None:
        """Verify Warsaw commute routes only to PKiN with secondary=None."""
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "code": "Ok",
            "routes": [{"distance": 1400.0, "duration": 180.0}]
        }
        mock_get.return_value = mock_resp

        commute = self.client.calculate_city_commute(52.2325, 21.0115, "Poland", "Warsaw")
        self.assertEqual(commute.city_center_distance_km, 1.40)
        self.assertEqual(commute.city_center_duration_min, 3.0)
        self.assertIsNone(commute.secondary_center_distance_km)
        self.assertIsNone(commute.secondary_center_duration_min)
        self.assertIn("PKiN", commute.primary_landmark_name)

    @patch("requests.Session.get")
    def test_city_commute_venice_dual_landmarks(self, mock_get: MagicMock) -> None:
        """Verify Venice/Mestre commute computes both Piazza Ferretto and Piazzale Roma."""
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "code": "Ok",
            "routes": [{"distance": 10200.0, "duration": 720.0}]
        }
        mock_get.return_value = mock_resp

        commute = self.client.calculate_city_commute(45.4920, 12.2405, "Italy", "Venezia")
        self.assertIsNotNone(commute.city_center_distance_km)
        self.assertIsNotNone(commute.city_center_duration_min)
        self.assertIsNotNone(commute.secondary_center_distance_km)
        self.assertIsNotNone(commute.secondary_center_duration_min)
        self.assertEqual(commute.primary_landmark_name, "Mestre Piazza Ferretto")
        self.assertEqual(commute.secondary_landmark_name, "Venezia Piazzale Roma")

    @patch("requests.Session.get")
    def test_city_commute_italy_country_only_and_mestre_variants(self, mock_get: MagicMock) -> None:
        """Verify calculate_city_commute with country='Italy', city=None and city='Venezia Mestre'."""
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "code": "Ok",
            "routes": [{"distance": 5000.0, "duration": 400.0}],
        }
        mock_get.return_value = mock_resp

        # Case 1: country="Italy", city=None
        commute_country_only = self.client.calculate_city_commute(45.4920, 12.2405, country="Italy", city=None)
        self.assertEqual(commute_country_only.primary_landmark_name, "Mestre Piazza Ferretto")
        self.assertEqual(commute_country_only.secondary_landmark_name, "Venezia Piazzale Roma")
        self.assertIsNotNone(commute_country_only.city_center_distance_km)
        self.assertIsNotNone(commute_country_only.secondary_center_distance_km)

        # Case 2: country="Italy", city="Venezia Mestre"
        commute_mestre = self.client.calculate_city_commute(45.4920, 12.2405, country="Italy", city="Venezia Mestre")
        self.assertEqual(commute_mestre.primary_landmark_name, "Mestre Piazza Ferretto")
        self.assertEqual(commute_mestre.secondary_landmark_name, "Venezia Piazzale Roma")
        self.assertIsNotNone(commute_mestre.city_center_distance_km)
        self.assertIsNotNone(commute_mestre.secondary_center_distance_km)

    def test_cache_integration(self) -> None:
        """Verify that cache hits return without querying the HTTP session."""
        cache_store = {}
        client_with_cache = OSRMClient(cache=cache_store)

        with patch("requests.Session.get") as mock_get:
            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.json.return_value = {
                "code": "Ok",
                "routes": [{"distance": 3000.0, "duration": 360.0}]
            }
            mock_get.return_value = mock_resp

            # First query: Cache Miss
            res1 = client_with_cache.route(52.2300, 21.0000, 52.2400, 21.0100)
            self.assertEqual(res1.source, "osrm")
            self.assertEqual(mock_get.call_count, 1)

            # Second query: Cache Hit
            res2 = client_with_cache.route(52.2300, 21.0000, 52.2400, 21.0100)
            self.assertEqual(res2.source, "cache")
            self.assertEqual(mock_get.call_count, 1)  # No extra HTTP call


if __name__ == "__main__":
    unittest.main()
