"""
Unit tests for OverpassClient, OSM amenity queries, and hermetic offline fallbacks.
Hermetic execution: verifies mirror rotation, kinematics, and brand filtering.
"""

import json
import os
import unittest
from unittest.mock import MagicMock, patch
import requests

from src.enrichment.geo_utils import (
    calculate_walking_metrics,
    haversine_distance,
)
from src.enrichment.overpass_client import (
    OverpassAmenitiesResult,
    OverpassClient,
    OverpassError,
    SUPERMARKET_BRANDS,
    SupermarketInfo,
)


class TestOverpassClient(unittest.TestCase):
    """Hermetic unit tests for Overpass client and amenities extraction."""

    def setUp(self) -> None:
        self.client = OverpassClient(timeout=2.0, min_delay_seconds=0.0, mock_mode=False)

    def test_haversine_distance_accuracy(self) -> None:
        """Verify Haversine distance between PKiN (52.2318, 21.0060) and Chmielna (52.2325, 21.0115)."""
        dist = haversine_distance(52.2318, 21.0060, 52.2325, 21.0115)
        # Expected straight line is ~382m
        self.assertAlmostEqual(dist, 382.0, delta=25.0)

    def test_walking_kinematics_formula(self) -> None:
        """Verify walking distance factor 1.20 and speed 1.33 m/s (~80 m/min)."""
        walk_dist, walk_time = calculate_walking_metrics(1000.0)
        self.assertEqual(walk_dist, 1200.0)
        # 1200 / (1.33 * 60) = 15.037 min -> 15.0 min
        self.assertAlmostEqual(walk_time, 15.0, delta=0.2)

        zero_dist, zero_time = calculate_walking_metrics(0.0)
        self.assertEqual(zero_dist, 0.0)
        self.assertEqual(zero_time, 0.0)

    def test_poland_supermarket_brand_recognition(self) -> None:
        """Verify Polish supermarket chain brand regex patterns."""
        brand_re = SUPERMARKET_BRANDS["poland"]
        self.assertTrue(brand_re.search("Biedronka"))
        self.assertTrue(brand_re.search("Lidl Puławska"))
        self.assertTrue(brand_re.search("Carrefour Market"))
        self.assertTrue(brand_re.search("Auchan"))
        self.assertTrue(brand_re.search("Dino"))
        self.assertFalse(brand_re.search("Zara Home"))
        self.assertFalse(brand_re.search("Apteka Ziko"))

    def test_italy_supermarket_brand_recognition(self) -> None:
        """Verify Italian supermarket chain brand regex patterns."""
        brand_re = SUPERMARKET_BRANDS["italy"]
        self.assertTrue(brand_re.search("Conad City"))
        self.assertTrue(brand_re.search("Coop Alleanza"))
        self.assertTrue(brand_re.search("Esselunga"))
        self.assertTrue(brand_re.search("Pam Local"))
        self.assertTrue(brand_re.search("Despar"))
        self.assertTrue(brand_re.search("Eurospar"))
        self.assertTrue(brand_re.search("Interspar"))
        self.assertTrue(brand_re.search("Alìper"))
        self.assertFalse(brand_re.search("Pasticceria"))
        self.assertFalse(brand_re.search("Farmacia Centrale"))

    @patch("requests.post")
    def test_mirror_failover_on_http_502(self, mock_post: MagicMock) -> None:
        """Verify mirror rotation when primary mirror returns HTTP 502."""
        resp_502 = MagicMock()
        resp_502.status_code = 502

        resp_200 = MagicMock()
        resp_200.status_code = 200
        resp_200.json.return_value = {"elements": []}

        mock_post.side_effect = [resp_502, resp_200]

        data = self.client.query("[out:json];node(1);out;")
        self.assertEqual(data, {"elements": []})
        self.assertEqual(mock_post.call_count, 2)

    @patch("requests.post")
    def test_mirror_failover_on_timeout(self, mock_post: MagicMock) -> None:
        """Verify mirror rotation when primary mirror encounters socket Timeout."""
        resp_200 = MagicMock()
        resp_200.status_code = 200
        resp_200.json.return_value = {"elements": []}

        mock_post.side_effect = [requests.Timeout("Connection timed out"), resp_200]

        data = self.client.query("[out:json];node(1);out;")
        self.assertEqual(data, {"elements": []})
        self.assertEqual(mock_post.call_count, 2)

    @patch("requests.post")
    def test_all_mirrors_exhausted_raises_error_in_live_query(self, mock_post: MagicMock) -> None:
        """Verify OverpassError is raised when all mirrors in the pool fail."""
        resp_500 = MagicMock()
        resp_500.status_code = 500
        mock_post.return_value = resp_500

        with self.assertRaises(OverpassError):
            self.client.query("[out:json];node(1);out;")

    @patch("requests.post")
    def test_all_mirrors_exhausted_falls_back_to_mock_in_get_amenities(self, mock_post: MagicMock) -> None:
        """Verify get_amenities gracefully falls back to hermetic mock when mirrors fail."""
        mock_post.side_effect = requests.ConnectionError("Network unavailable")

        # Query near Chmielna sample listing
        res = self.client.get_amenities(52.2325, 21.0115, "Poland")
        self.assertIsInstance(res, OverpassAmenitiesResult)
        self.assertIn("Biedronka", res.nearest_supermarket.name)
        self.assertGreater(res.parks_count_within_1km, 0)
        self.assertGreater(res.schools_count_within_1km, 0)

    @patch("requests.post")
    def test_single_pass_combined_parsing(self, mock_post: MagicMock) -> None:
        """Verify parsing of unified single-pass Overpass element payload."""
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "elements": [
                # Supermarket
                {
                    "type": "node",
                    "id": 101,
                    "lat": 52.2330,
                    "lon": 21.0120,
                    "tags": {"shop": "supermarket", "name": "Biedronka"},
                },
                # Parks
                {
                    "type": "way",
                    "id": 201,
                    "center": {"lat": 52.2340, "lon": 21.0130},
                    "tags": {"leisure": "park", "name": "Park Świętokrzyski"},
                },
                # Schools
                {
                    "type": "node",
                    "id": 301,
                    "lat": 52.2310,
                    "lon": 21.0100,
                    "tags": {"amenity": "school", "name": "Liceum"},
                },
                # Transit
                {
                    "type": "node",
                    "id": 401,
                    "lat": 52.2320,
                    "lon": 21.0110,
                    "tags": {"station": "subway", "name": "Centrum"},
                },
            ]
        }
        mock_post.return_value = mock_resp

        res = self.client.get_amenities(52.2325, 21.0115, "Poland")
        self.assertEqual(res.nearest_supermarket.name, "Biedronka")
        self.assertGreater(res.nearest_supermarket.walking_distance_m, 0.0)
        self.assertGreater(res.nearest_supermarket.walking_time_min, 0.0)
        self.assertEqual(res.parks_count_within_1km, 1)
        self.assertEqual(res.schools_count_within_1km, 1)
        self.assertGreater(res.transit_distance_m, 0.0)

    @patch("requests.post")
    def test_park_deduplication(self, mock_post: MagicMock) -> None:
        """Verify multiple OSM ways sharing the same park name are counted once."""
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "elements": [
                {
                    "type": "way",
                    "id": 1,
                    "center": {"lat": 52.2080, "lon": 21.0180},
                    "tags": {"leisure": "park", "name": "Park Morskie Oko"},
                },
                {
                    "type": "way",
                    "id": 2,
                    "center": {"lat": 52.2082, "lon": 21.0182},
                    "tags": {"leisure": "park", "name": "Park Morskie Oko"},
                },
                {
                    "type": "way",
                    "id": 3,
                    "center": {"lat": 52.2084, "lon": 21.0184},
                    "tags": {"leisure": "park", "name": "Park Morskie Oko"},
                },
            ]
        }
        mock_post.return_value = mock_resp

        res = self.client.get_amenities(52.2085, 21.0182, "Poland")
        self.assertEqual(res.parks_count_within_1km, 1)

    @patch("requests.post")
    def test_transit_stop_closest_selection(self, mock_post: MagicMock) -> None:
        """Verify the closest transit stop is selected among multiple candidates."""
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "elements": [
                {
                    "type": "node",
                    "id": 1,
                    "lat": 52.2350,  # ~300m away
                    "lon": 21.0115,
                    "tags": {"highway": "bus_stop"},
                },
                {
                    "type": "node",
                    "id": 2,
                    "lat": 52.2330,  # ~55m away
                    "lon": 21.0115,
                    "tags": {"railway": "tram_stop"},
                },
            ]
        }
        mock_post.return_value = mock_resp

        transit_dist = self.client.find_nearest_transit(52.2325, 21.0115)
        self.assertAlmostEqual(transit_dist, 55.6, delta=10.0)

    def test_hermetic_offline_sample_fixtures(self) -> None:
        """Verify mock_mode produces deterministic results matching fixtures."""
        mock_client = OverpassClient(mock_mode=True)

        # sample_wa_01
        sm = mock_client.find_nearest_supermarket(52.2325, 21.0115, "Poland")
        name, w_dist, w_time = sm
        self.assertIn("Biedronka", name)
        self.assertAlmostEqual(w_dist, 216.0, delta=10.0)
        self.assertAlmostEqual(w_time, 2.7, delta=0.5)

        # sample_ve_01
        sm_ve = mock_client.find_nearest_supermarket(45.4920, 12.2405, "Italy")
        name_ve, w_dist_ve, w_time_ve = sm_ve
        self.assertIn("PAM", name_ve)
        self.assertAlmostEqual(w_dist_ve, 180.0, delta=10.0)

    @patch("requests.post")
    def test_custom_user_agent_header(self, mock_post: MagicMock) -> None:
        """Verify that requests include custom User-Agent to avoid anti-bot blocks."""
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"elements": []}
        mock_post.return_value = mock_resp

        self.client.query("[out:json];node(1);out;")
        headers = mock_post.call_args[1].get("headers", {})
        self.assertIn("User-Agent", headers)
        self.assertIn("RentSearch/2.0", headers["User-Agent"])
        self.assertIn("bot@rentsearch.local", headers["User-Agent"])

    def test_default_mirrors_and_timeout(self) -> None:
        """Verify European mirror ovp.dresel.systems is prioritized and timeout is 3.5s."""
        client = OverpassClient(mock_mode=True)
        self.assertEqual(client.timeout, 3.5)
        self.assertEqual(client.mirrors[0], "https://ovp.dresel.systems/api/interpreter")
        self.assertEqual(client.mirrors[1], "https://overpass.private.coffee/api/interpreter")

    @patch("requests.post")
    def test_circuit_breaker_trips_to_open_after_two_failures(self, mock_post: MagicMock) -> None:
        """Verify circuit breaker trips to OPEN after 2 consecutive query failures across mirrors."""
        client = OverpassClient(
            mirrors=["https://m1.local", "https://m2.local"],
            timeout=1.0,
            mock_mode=False,
            min_delay_seconds=0.0,
            failure_threshold=2,
            circuit_cooldown_sec=60.0,
        )

        resp_500 = MagicMock()
        resp_500.status_code = 500
        mock_post.return_value = resp_500

        self.assertEqual(client.circuit_state, "CLOSED")
        self.assertFalse(client.is_circuit_open())

        # Query 1 fails across all mirrors
        with self.assertRaises(OverpassError):
            client.query("[out:json];node(1);out;")
        self.assertEqual(client.circuit_state, "CLOSED")
        self.assertEqual(client._consecutive_failures, 1)

        # Query 2 fails across all mirrors -> trips circuit to OPEN
        with self.assertRaises(OverpassError):
            client.query("[out:json];node(2);out;")
        self.assertEqual(client.circuit_state, "OPEN")
        self.assertTrue(client.is_circuit_open())

        # Query 3: while OPEN, must fail fast (0ms) without calling requests.post
        call_count_before = mock_post.call_count
        with self.assertRaises(OverpassError) as ctx:
            client.query("[out:json];node(3);out;")
        self.assertIn("circuit breaker is OPEN", str(ctx.exception))
        # Zero additional network calls made
        self.assertEqual(mock_post.call_count, call_count_before)

    @patch("requests.post")
    def test_circuit_breaker_half_open_probe_success(self, mock_post: MagicMock) -> None:
        """Verify half-open probe resets circuit to CLOSED on successful response."""
        client = OverpassClient(
            mirrors=["https://m1.local"],
            timeout=1.0,
            mock_mode=False,
            min_delay_seconds=0.0,
            circuit_cooldown_sec=0.05,  # 50ms cooldown for fast test
        )
        client.trip_circuit(duration_sec=0.05)
        self.assertTrue(client.is_circuit_open())

        # Wait for cooldown to expire
        import time
        time.sleep(0.06)
        self.assertEqual(client.circuit_state, "HALF_OPEN")

        # Probe succeeds
        resp_200 = MagicMock()
        resp_200.status_code = 200
        resp_200.json.return_value = {"elements": []}
        mock_post.return_value = resp_200

        data = client.query("[out:json];probe;out;")
        self.assertEqual(data, {"elements": []})
        self.assertEqual(client.circuit_state, "CLOSED")
        self.assertEqual(client._consecutive_failures, 0)

    @patch("requests.post")
    def test_circuit_breaker_half_open_probe_failure_reopens(self, mock_post: MagicMock) -> None:
        """Verify half-open probe failure trips circuit immediately back to OPEN."""
        client = OverpassClient(
            mirrors=["https://m1.local"],
            timeout=1.0,
            mock_mode=False,
            min_delay_seconds=0.0,
            circuit_cooldown_sec=60.0,
        )
        client.trip_circuit(duration_sec=0.01)
        import time
        time.sleep(0.02)
        self.assertEqual(client.circuit_state, "HALF_OPEN")

        resp_502 = MagicMock()
        resp_502.status_code = 502
        mock_post.return_value = resp_502

        with self.assertRaises(OverpassError):
            client.query("[out:json];probe;out;")
        self.assertEqual(client.circuit_state, "OPEN")
        self.assertTrue(client.is_circuit_open())

    @patch("requests.post")
    def test_query_all_context_consolidated(self, mock_post: MagicMock) -> None:
        """Verify query_all_context returns both amenities and hazard elements in one call."""
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "elements": [
                {
                    "type": "node",
                    "id": 1,
                    "lat": 52.2330,
                    "lon": 21.0120,
                    "tags": {"shop": "supermarket", "name": "Biedronka"},
                },
                {
                    "type": "way",
                    "id": 2,
                    "center": {"lat": 52.2340, "lon": 21.0130},
                    "tags": {"leisure": "park", "name": "Park Świętokrzyski"},
                },
                {
                    "type": "node",
                    "id": 3,
                    "lat": 52.2310,
                    "lon": 21.0100,
                    "tags": {"amenity": "school", "name": "Szkoła Podstawowa"},
                },
                {
                    "type": "node",
                    "id": 4,
                    "lat": 52.2320,
                    "lon": 21.0110,
                    "tags": {"highway": "bus_stop"},
                },
                {
                    "type": "way",
                    "id": 5,
                    "center": {"lat": 52.2288, "lon": 21.0028},
                    "tags": {"railway": "rail"},
                },
            ]
        }
        mock_post.return_value = mock_resp

        amenities, hazards = self.client.query_all_context(52.2325, 21.0115, "Poland")
        self.assertEqual(amenities.nearest_supermarket.name, "Biedronka")
        self.assertEqual(amenities.parks_count_within_1km, 1)
        self.assertEqual(amenities.schools_count_within_1km, 1)
        self.assertEqual(len(hazards), 1)
        self.assertEqual(hazards[0]["tags"]["railway"], "rail")
        self.assertEqual(mock_post.call_count, 1)

    def test_consolidated_query_ql_structure(self) -> None:
        """Verify consolidated Overpass QL includes scoped radii and limit."""
        client = OverpassClient(mock_mode=True)
        ql = client._build_consolidated_query(52.2318, 21.0060, "poland")
        self.assertIn("around:1000", ql)  # supermarket, wastewater
        self.assertIn("around:800", ql)   # park, school
        self.assertIn("around:400", ql)   # bus stop
        self.assertIn("around:300", ql)   # industrial
        self.assertIn("around:150", ql)   # railway, motorway
        self.assertIn("out center 50;", ql)


if __name__ == "__main__":
    unittest.main()
