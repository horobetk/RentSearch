"""
Unit Test Suite: Export and Synchronization (tests/test_export.py)
Tests local storage export (CSV with utf-8-sig BOM, RFC 4180 quoting, JSON),
hermetic MockWebhookServer lifecycle and redirect echo mechanics,
and SheetsClient tab partitioning, retry policy, and formula injection protection.
"""

from __future__ import annotations

import csv
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

import requests

from src.export.local_export import (
    EXPORT_COLUMNS,
    export_csv,
    export_json,
    prepare_export_rows,
)
from src.export.mock_webhook_server import MockWebhookServer
from src.export.sheets_client import SheetsClient, sync_listings
from src.models.listing import (
    CostBreakdown,
    EnrichedListing,
    GeoEnrichment,
    MultimodalAnalysis,
    PetPolicy,
    RentalListing,
    RenovationGrade,
)


class TestMockWebhookServer(unittest.TestCase):
    """Hermetic unit tests for MockWebhookServer lifecycle and HTTP endpoints."""

    def test_lifecycle_context_manager(self) -> None:
        """Test server starts, binds ephemeral port > 1024, responds to health probe, and cleanly stops."""
        with MockWebhookServer() as server:
            self.assertGreater(server.assigned_port, 1024)
            self.assertTrue(server.url.startswith("http://127.0.0.1:"))
            self.assertTrue(server.url.endswith("/macros/s/mock-webhook/exec"))

            # Health probe endpoint
            health_url = f"http://127.0.0.1:{server.assigned_port}/health"
            resp = requests.get(health_url, timeout=2.0)
            self.assertEqual(resp.status_code, 200)
            data = resp.json()
            self.assertEqual(data.get("status"), "active")
            self.assertEqual(data.get("service"), "MockWebhookServer")

    def test_direct_200_post(self) -> None:
        """Test direct 200 OK mode receiving and recording a single listing payload."""
        with MockWebhookServer() as server:
            payload = {
                "sheet_tab": "Poland (Warszawa)",
                "country": "Poland",
                "currency": "PLN",
                "items": [{"id": "pl_01", "title": "Kawalerka Mokotów", "price": 3200}],
            }
            resp = requests.post(server.url, json=payload, timeout=2.0)
            self.assertEqual(resp.status_code, 200)
            data = resp.json()
            self.assertEqual(data.get("status"), "success")
            self.assertEqual(data.get("rows_added"), 1)
            self.assertEqual(data.get("sheet_tab"), "Poland (Warszawa)")

            self.assertEqual(len(server.received_payloads), 1)
            self.assertEqual(server.received_payloads[0]["items"][0]["id"], "pl_01")
            self.assertEqual(len(server.received_requests), 1)
            self.assertEqual(server.received_requests[0]["method"], "POST")

    def test_batch_post_rows_added(self) -> None:
        """Test batch payload correctly calculates rows_added and captures all items."""
        with MockWebhookServer() as server:
            payload = {
                "sheet_tab": "Italy (Venezia)",
                "country": "Italy",
                "currency": "EUR",
                "items": [
                    {"id": "it_01", "title": "Appartamento Mestre"},
                    {"id": "it_02", "title": "Monolocale Santa Croce"},
                    {"id": "it_03", "title": "Bilocale Cannaregio"},
                ],
            }
            resp = requests.post(server.url, json=payload, timeout=2.0)
            self.assertEqual(resp.status_code, 200)
            data = resp.json()
            self.assertEqual(data.get("rows_added"), 3)
            self.assertEqual(len(server.received_payloads[0]["items"]), 3)

    def test_302_redirect_mode(self) -> None:
        """Test Apps Script 302 redirect mode is followed seamlessly to echo endpoint."""
        with MockWebhookServer(simulate_redirect=True) as server:
            payload = {
                "sheet_tab": "Poland (Warszawa)",
                "items": [{"id": "redir_01", "title": "Redirect Test"}],
            }
            # requests.post with allow_redirects=True follows 302 -> GET /macros/echo
            resp = requests.post(server.url, json=payload, allow_redirects=True, timeout=3.0)
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(len(resp.history), 1)
            self.assertEqual(resp.history[0].status_code, 302)
            self.assertTrue("/macros/echo" in resp.history[0].headers["Location"])

            data = resp.json()
            self.assertEqual(data.get("status"), "success")
            self.assertEqual(data.get("rows_added"), 1)

            # Both POST and GET requests should be logged
            self.assertEqual(len(server.received_requests), 2)
            self.assertEqual(server.received_requests[0]["method"], "POST")
            self.assertEqual(server.received_requests[1]["method"], "GET")

    def test_simulated_error_responses(self) -> None:
        """Test simulated HTTP errors (500, 403)."""
        # Test HTTP 500
        with MockWebhookServer(error_status=500, error_message="Internal Script Error") as server:
            resp = requests.post(server.url, json={"test": 1}, timeout=2.0)
            self.assertEqual(resp.status_code, 500)
            self.assertEqual(resp.json().get("status"), "error")
            self.assertIn("Internal Script Error", resp.json().get("message", ""))

        # Test HTTP 403
        with MockWebhookServer(error_status=403, error_message="Unauthorized") as server:
            resp = requests.post(server.url, json={"test": 1}, timeout=2.0)
            self.assertEqual(resp.status_code, 403)
            self.assertEqual(resp.json().get("status"), "error")

    def test_malformed_json_handling(self) -> None:
        """Test malformed request body returns 400 Bad Request."""
        with MockWebhookServer() as server:
            resp = requests.post(
                server.url,
                data=b"not valid json {{{",
                headers={"Content-Type": "application/json"},
                timeout=2.0,
            )
            self.assertEqual(resp.status_code, 400)
            self.assertEqual(resp.json().get("status"), "error")
            self.assertIn("Malformed JSON", resp.json().get("message", ""))

    def test_utf8_diacritics_fidelity(self) -> None:
        """Test Polish and Italian diacritics are preserved intact across POST."""
        with MockWebhookServer() as server:
            payload = {
                "polish_text": "Zażółć gęślą jaźń — Śródmieście, Wola, Mokotów (zł 4 500 / mies.)",
                "italian_text": "Appartamento con terrazza e caffè in centro a Venezia — € 1.200 / mese",
            }
            resp = requests.post(server.url, json=payload, timeout=2.0)
            self.assertEqual(resp.status_code, 200)

            rec = server.received_payloads[0]
            self.assertEqual(rec["polish_text"], payload["polish_text"])
            self.assertEqual(rec["italian_text"], payload["italian_text"])

    def test_clear_resets_history(self) -> None:
        """Test server.clear() resets history."""
        with MockWebhookServer() as server:
            requests.post(server.url, json={"id": 1}, timeout=2.0)
            self.assertEqual(len(server.received_payloads), 1)

            server.clear()
            self.assertEqual(len(server.received_payloads), 0)
            self.assertEqual(len(server.received_requests), 0)

    def test_sequential_port_release(self) -> None:
        """Test sequential startup and shutdown releases ports without address collision."""
        for _ in range(5):
            with MockWebhookServer() as s:
                resp = requests.get(f"http://127.0.0.1:{s.assigned_port}/health", timeout=1.0)
                self.assertEqual(resp.status_code, 200)

    def test_get_not_found(self) -> None:
        """Test unhandled GET paths return 404."""
        with MockWebhookServer() as server:
            resp = requests.get(f"http://127.0.0.1:{server.assigned_port}/unknown/path", timeout=1.0)
            self.assertEqual(resp.status_code, 404)
            self.assertEqual(resp.json().get("status"), "error")


class TestSheetsClient(unittest.TestCase):
    """Unit tests for SheetsClient partitioning, retry logic, offline degradation, and sanitization."""

    def setUp(self) -> None:
        self.warsaw_listing = EnrichedListing(
            id="wa_01",
            source="sample",
            country="Poland",
            city="Warsaw",
            title="Mieszkanie Śródmieście",
            url="https://www.otodom.pl/pl/oferta/wa_01",
            price_pln=3500.0,
            admin_fee=500.0,
            area_sqm=50.0,
            rooms=2,
            latitude=52.23,
            longitude=21.01,
            description="Piękne mieszkanie",
            photos=["https://example.com/p1.jpg"],
            geo=GeoEnrichment(
                city_center_distance_km=2.1,
                city_center_duration_min=12.0,
                nearest_supermarket_name="Biedronka",
                nearest_supermarket_distance_m=150.0,
                nearest_supermarket_walk_min=2.0,
                parks_count_within_1km=3,
                schools_count_within_1km=2,
                transit_distance_m=80.0,
                hazard_flags=[],
                hazard_count=0,
            ),
            ai=MultimodalAnalysis(
                base_rent=3500.0,
                admin_fee=500.0,
                estimated_utilities=200.0,
                true_total_monthly_cost=4200.0,
                renovation_grade=RenovationGrade.MODERN.value,
                pet_policy=PetPolicy.ALLOWED.value,
                lease_terms="12 miesięcy",
                red_flags=[],
                suitability_score=90,
                summary="Świetna lokalizacja w centrum Warszawy.",
                cost_breakdown=CostBreakdown(
                    base_rent=3500.0,
                    admin_fee=500.0,
                    estimated_utilities=200.0,
                    true_total_monthly_cost=4200.0,
                    currency="PLN",
                ),
            ),
            processed_at=datetime.now(timezone.utc),
        )

        self.venice_listing = EnrichedListing(
            id="ve_01",
            source="sample",
            country="Italy",
            city="Venezia",
            title="Appartamento Mestre Centro",
            url="https://www.immobiliare.it/annunci/ve_01",
            price_eur=900.0,
            admin_fee=80.0,
            area_sqm=65.0,
            rooms=3,
            latitude=45.49,
            longitude=12.24,
            description="Bilocale luminoso",
            photos=["https://example.com/p2.jpg"],
            geo=GeoEnrichment(
                city_center_distance_km=1.5,
                city_center_duration_min=8.0,
                secondary_center_distance_km=9.5,
                secondary_center_duration_min=18.0,
                nearest_supermarket_name="Conad",
                nearest_supermarket_distance_m=200.0,
                nearest_supermarket_walk_min=2.5,
                parks_count_within_1km=2,
                schools_count_within_1km=1,
                transit_distance_m=120.0,
                hazard_flags=["Industrial Area (<300m)"],
                hazard_count=1,
            ),
            ai=MultimodalAnalysis(
                base_rent=900.0,
                admin_fee=80.0,
                estimated_utilities=120.0,
                true_total_monthly_cost=1100.0,
                renovation_grade=RenovationGrade.GOOD.value,
                pet_policy=PetPolicy.FORBIDDEN.value,
                lease_terms="4+4 anni",
                red_flags=["Spese condominiali escluse"],
                suitability_score=75,
                summary="Buon appartamento vicino alla stazione di Mestre.",
                cost_breakdown=CostBreakdown(
                    base_rent=900.0,
                    admin_fee=80.0,
                    estimated_utilities=120.0,
                    true_total_monthly_cost=1100.0,
                    currency="EUR",
                ),
            ),
            processed_at=datetime.now(timezone.utc),
        )

    def test_sync_with_missing_url(self) -> None:
        """When webhook_url is empty, sync returns status 'skipped' without errors."""
        client = SheetsClient(webhook_url="")
        self.assertFalse(client.is_configured())
        self.assertFalse(client.is_valid_url())
        res = client.sync([self.warsaw_listing])
        self.assertEqual(res["status"], "skipped")
        self.assertEqual(res["total_synced"], 0)
        self.assertIn("not configured", res["reason"])

    def test_sync_with_placeholder_url(self) -> None:
        """When webhook_url contains template placeholders, sync skips cleanly."""
        placeholders = [
            "https://script.google.com/macros/s/YOUR_DEPLOYMENT_ID/exec",
            "https://script.google.com/macros/s/your_gemini_api_key/exec",
            "https://example.com/macros/s/123/exec",
        ]
        for url in placeholders:
            client = SheetsClient(webhook_url=url)
            self.assertFalse(client.is_configured(), f"Should not be configured: {url}")
            res = client.sync([self.warsaw_listing])
            self.assertEqual(res["status"], "skipped")
            self.assertEqual(res["total_synced"], 0)

    def test_sync_with_invalid_url(self) -> None:
        """When webhook_url is syntactically invalid, sync returns status 'skipped'."""
        client = SheetsClient(webhook_url="not-a-valid-url")
        self.assertTrue(client.is_configured())
        self.assertFalse(client.is_valid_url())
        res = client.sync([self.warsaw_listing])
        self.assertEqual(res["status"], "skipped")
        self.assertEqual(res["total_synced"], 0)
        self.assertIn("Invalid webhook URL", res["reason"])

    def test_sync_empty_listings(self) -> None:
        """When listings sequence is empty, sync returns status 'success' with 0 synced."""
        with MockWebhookServer() as server:
            client = SheetsClient(webhook_url=server.url)
            res = client.sync([])
            self.assertEqual(res["status"], "success")
            self.assertEqual(res["total_synced"], 0)
            self.assertEqual(len(server.received_payloads), 0)

    def test_sync_partitioning_poland_and_italy(self) -> None:
        """When provided mixed Warsaw and Venice listings, sends two targeted payloads."""
        with MockWebhookServer() as server:
            client = SheetsClient(webhook_url=server.url)
            res = client.sync([self.warsaw_listing, self.venice_listing])

            self.assertEqual(res["status"], "success")
            self.assertEqual(res["total_synced"], 2)
            self.assertEqual(len(server.received_payloads), 2)

            tabs = {p["sheet_tab"]: p for p in server.received_payloads}
            self.assertIn("Poland (Warszawa)", tabs)
            self.assertIn("Italy (Venezia)", tabs)

            pl_payload = tabs["Poland (Warszawa)"]
            self.assertEqual(pl_payload["currency"], "PLN")
            self.assertEqual(len(pl_payload["items"]), 1)
            self.assertEqual(pl_payload["items"][0]["id"], "wa_01")

            it_payload = tabs["Italy (Venezia)"]
            self.assertEqual(it_payload["currency"], "EUR")
            self.assertEqual(len(it_payload["items"]), 1)
            self.assertEqual(it_payload["items"][0]["id"], "ve_01")

    def test_sync_with_302_redirect(self) -> None:
        """Verifies SheetsClient handles Apps Script 302 redirect smoothly."""
        with MockWebhookServer(simulate_redirect=True) as server:
            client = SheetsClient(webhook_url=server.url)
            res = client.sync([self.warsaw_listing])
            self.assertEqual(res["status"], "success")
            self.assertEqual(res["total_synced"], 1)

    def test_sync_server_error_and_retry(self) -> None:
        """Verifies exponential backoff and retry on transient 500 error, reporting error cleanly."""
        with MockWebhookServer(error_status=500, error_message="Internal Script Error") as server:
            # Use small backoff_factor so retry completes in milliseconds
            client = SheetsClient(
                webhook_url=server.url,
                timeout=2.0,
                max_retries=2,
                backoff_factor=0.01,
            )
            res = client.sync([self.warsaw_listing])
            self.assertEqual(res["status"], "error")
            self.assertEqual(res["total_synced"], 0)
            self.assertIn("Poland (Warszawa)", res["partitions"])
            self.assertEqual(res["partitions"]["Poland (Warszawa)"]["status"], "error")
            # Should have attempted max_retries = 2 times
            self.assertEqual(len(server.received_requests), 2)

    def test_formula_injection_escaping(self) -> None:
        r"""Verifies cells starting with dangerous characters (=+\-@) are prefixed with single quote."""
        injected_listing = EnrichedListing(
            id="inj_01",
            source="sample",
            country="Poland",
            city="Warsaw",
            title='=HYPERLINK("http://evil.com", "Malicious Title")',
            url="https://www.otodom.pl/pl/oferta/inj_01",
            price_pln=2500.0,
            area_sqm=40.0,
            rooms=1,
            latitude=52.2,
            longitude=21.0,
            description="+cmd|' /C calc'!A0",
            photos=[],
            ai=MultimodalAnalysis(
                base_rent=2500.0,
                admin_fee=0.0,
                estimated_utilities=0.0,
                true_total_monthly_cost=2500.0,
                renovation_grade="Medium",
                pet_policy="Allowed",
                lease_terms="@danger_formula",
                red_flags=["-suspicious_flag"],
                suitability_score=50,
                summary="=1+1",
                cost_breakdown=CostBreakdown(
                    base_rent=2500.0,
                    admin_fee=0.0,
                    estimated_utilities=0.0,
                    true_total_monthly_cost=2500.0,
                    currency="PLN",
                ),
            ),
        )

        client = SheetsClient()
        serialized = client.serialize_listing(injected_listing)
        self.assertTrue(serialized["title"].startswith("'"))
        self.assertTrue(serialized["ai_summary"].startswith("'"))
        self.assertTrue(serialized["lease_terms"].startswith("'"))
        self.assertTrue(serialized["red_flags"].startswith("'"))

    def test_sync_listings_facade(self) -> None:
        """Verifies module-level sync_listings() facade adhering to PROJECT.md contract."""
        with MockWebhookServer() as server:
            res = sync_listings([self.warsaw_listing], webhook_url=server.url)
            self.assertEqual(res["status"], "success")
            self.assertEqual(res["total_synced"], 1)

    def test_sync_polymorphism_rental_listing_and_dict(self) -> None:
        """Verifies sync safely accepts RentalListing and dict inputs."""
        raw_listing = RentalListing(
            id="raw_01",
            source="sample",
            country="Poland",
            city="Warsaw",
            title="Raw Listing",
            url="https://example.com/raw_01",
            price_pln=2000.0,
            area_sqm=35.0,
            rooms=1,
            latitude=52.2,
            longitude=21.0,
            description="Raw",
            photos=[],
        )
        with MockWebhookServer() as server:
            client = SheetsClient(webhook_url=server.url)
            res = client.sync([raw_listing])
            self.assertEqual(res["status"], "success")
            self.assertEqual(res["total_synced"], 1)

    def test_backward_compatible_aliases(self) -> None:
        """Verifies serialized listing contains legacy aliases for backward compatibility."""
        client = SheetsClient()
        row = client.serialize_listing(self.warsaw_listing)
        self.assertEqual(row["district"], "Warsaw")
        self.assertEqual(row["total_real_price"], 4200.0)
        self.assertEqual(row["base_rent"], 3500.0)
        self.assertEqual(row["estimated_utilities"], 200.0)
        self.assertEqual(row["commute_car_minutes"], 12.0)
        self.assertEqual(row["nearest_supermarket"], "Biedronka")
        self.assertEqual(row["ai_fit_score"], 90)

    def test_unknown_country_partition(self) -> None:
        """Verifies unknown countries are mapped to generic country (city) tab."""
        spain_listing = RentalListing(
            id="es_01",
            source="sample",
            country="Spain",
            city="Madrid",
            title="Piso Centro",
            url="https://example.com/es_01",
            price_eur=1200.0,
            area_sqm=70.0,
            rooms=2,
            latitude=40.41,
            longitude=-3.70,
            description="Piso",
            photos=[],
        )
        client = SheetsClient()
        partitions = client.partition_listings([spain_listing])
        self.assertIn("Spain (Madrid)", partitions)


class TestLocalExport(unittest.TestCase):
    """Unit tests for local CSV (utf-8-sig) and JSON export."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.out_dir = Path(self.temp_dir.name)

        self.sample_enriched = EnrichedListing(
            id="wa_exp_01",
            source="otodom",
            country="Poland",
            city="Warsaw",
            title='Mieszkanie "Mokotów", ul. Marszałkowska',
            url="https://www.otodom.pl/pl/oferta/wa_exp_01",
            price_pln=3800.0,
            admin_fee=600.0,
            area_sqm=52.5,
            rooms=2,
            latitude=52.21,
            longitude=21.02,
            description="Opis z polskimi znakami: ą, ć, ę, ł, ń, ó, ś, ź, ż.",
            photos=["https://example.com/photo1.jpg"],
            geo=GeoEnrichment(
                city_center_distance_km=3.2,
                city_center_duration_min=14.5,
                nearest_supermarket_name="Lidl",
                nearest_supermarket_distance_m=180.0,
                nearest_supermarket_walk_min=2.2,
                parks_count_within_1km=4,
                schools_count_within_1km=3,
                transit_distance_m=95.0,
                hazard_flags=[],
                hazard_count=0,
            ),
            ai=MultimodalAnalysis(
                base_rent=3800.0,
                admin_fee=600.0,
                estimated_utilities=250.0,
                true_total_monthly_cost=4650.0,
                renovation_grade=RenovationGrade.LUXURY.value,
                pet_policy=PetPolicy.ALLOWED.value,
                lease_terms="Min. 12 m-cy",
                red_flags=["Kaucja 2-miesięczna"],
                suitability_score=95,
                summary="Eleganckie mieszkanie z widokiem.\nBlisko parku i metra.",
                cost_breakdown=CostBreakdown(
                    base_rent=3800.0,
                    admin_fee=600.0,
                    estimated_utilities=250.0,
                    true_total_monthly_cost=4650.0,
                    currency="PLN",
                ),
            ),
            processed_at=datetime.now(timezone.utc),
        )

        self.sample_italian = EnrichedListing(
            id="ve_exp_02",
            source="immobiliare",
            country="Italy",
            city="Venezia",
            title="Appartamento con terrazza a Mestre, caffè e negozi",
            url="https://www.immobiliare.it/annunci/ve_exp_02",
            price_eur=950.0,
            admin_fee=90.0,
            area_sqm=70.0,
            rooms=3,
            latitude=45.49,
            longitude=12.24,
            description="Caratteri italiani: à, è, é, ì, ò, ù.",
            photos=[],
            geo=None,
            ai=None,
            processed_at=datetime.now(timezone.utc),
        )

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_export_csv_schema_and_headers(self) -> None:
        """Verifies CSV contains all 35 canonical columns in exact sequence."""
        csv_file = self.out_dir / "results.csv"
        export_csv([self.sample_enriched], csv_file)

        self.assertTrue(csv_file.exists())
        with open(csv_file, "r", encoding="utf-8-sig", newline="") as f:
            reader = csv.reader(f)
            header = next(reader)
            self.assertEqual(len(header), 35)
            self.assertEqual(header, EXPORT_COLUMNS)

            row = next(reader)
            self.assertEqual(len(row), 35)
            self.assertEqual(row[0], "wa_exp_01")
            self.assertEqual(row[2], "Poland")
            self.assertEqual(row[3], "Warsaw")

    def test_export_csv_diacritics_utf8_sig(self) -> None:
        """Verifies UTF-8-SIG BOM (\\xef\\xbb\\xbf) at byte 0 and diacritics fidelity."""
        csv_file = self.out_dir / "diacritics.csv"
        export_csv([self.sample_enriched, self.sample_italian], csv_file)

        # Check raw bytes for UTF-8-SIG BOM
        with open(csv_file, "rb") as f:
            raw_bytes = f.read()
            self.assertTrue(raw_bytes.startswith(b"\xef\xbb\xbf"))
            # Confirm no double CRLF
            self.assertNotIn(b"\r\r\n", raw_bytes)

        # Check round-trip reading with utf-8-sig
        with open(csv_file, "r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            rows = list(reader)
            self.assertEqual(len(rows), 2)
            # Polish diacritics
            self.assertIn("Mokotów", rows[0]["title"])
            self.assertIn("Marszałkowska", rows[0]["title"])
            # Italian diacritics
            self.assertIn("caffè", rows[1]["title"])

    def test_export_csv_quoting_and_newlines(self) -> None:
        """Verifies RFC 4180 quoting on quotes, commas, and multiline text."""
        csv_file = self.out_dir / "quoting.csv"
        export_csv([self.sample_enriched], csv_file)

        with open(csv_file, "r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            rows = list(reader)
            # Title has commas and quotes
            self.assertEqual(rows[0]["title"], 'Mieszkanie "Mokotów", ul. Marszałkowska')
            # ai_summary has embedded newline
            self.assertEqual(
                rows[0]["ai_summary"],
                "Eleganckie mieszkanie z widokiem.\nBlisko parku i metra.",
            )

    def test_export_csv_none_handling(self) -> None:
        """Verifies None values format as empty strings between commas."""
        csv_file = self.out_dir / "none_handling.csv"
        export_csv([self.sample_italian], csv_file)

        with open(csv_file, "r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            rows = list(reader)
            self.assertEqual(rows[0]["price_pln"], "")
            self.assertEqual(rows[0]["center_dist_km"], "")
            self.assertEqual(rows[0]["hazard_flags"], "Not Evaluated")

    def test_export_csv_empty_listings(self) -> None:
        """Verifies exporting an empty sequence writes the 35 headers and 0 data rows."""
        csv_file = self.out_dir / "empty.csv"
        export_csv([], csv_file)

        with open(csv_file, "r", encoding="utf-8-sig", newline="") as f:
            reader = csv.reader(f)
            header = next(reader)
            self.assertEqual(header, EXPORT_COLUMNS)
            rows = list(reader)
            self.assertEqual(len(rows), 0)

    def test_export_json_formatting_and_diacritics(self) -> None:
        """Verifies JSON is valid, RFC 8259 compliant (no BOM), indent=2, and has raw diacritics."""
        json_file = self.out_dir / "results.json"
        export_json([self.sample_enriched, self.sample_italian], json_file)

        with open(json_file, "rb") as f:
            raw_bytes = f.read()
            self.assertFalse(raw_bytes.startswith(b"\xef\xbb\xbf"), "JSON must NOT contain BOM")

        with open(json_file, "r", encoding="utf-8") as f:
            data = json.load(f)
            self.assertEqual(len(data), 2)
            self.assertEqual(data[0]["id"], "wa_exp_01")
            self.assertEqual(data[0]["suitability_score"], 95)
            self.assertIn("Mokotów", data[0]["title"])
            self.assertIn("caffè", data[1]["title"])

    def test_export_json_empty_listings(self) -> None:
        """Verifies exporting an empty sequence writes '[]\\n'."""
        json_file = self.out_dir / "empty.json"
        export_json([], json_file)

        with open(json_file, "r", encoding="utf-8") as f:
            content = f.read()
            self.assertEqual(content, "[]\n")

    def test_export_json_as_rows_false(self) -> None:
        """Verifies exporting with as_rows=False serializes model dictionaries."""
        json_file = self.out_dir / "models.json"
        export_json([self.sample_enriched], json_file, as_rows=False)

        with open(json_file, "r", encoding="utf-8") as f:
            data = json.load(f)
            self.assertEqual(len(data), 1)
            self.assertIn("geo", data[0])
            self.assertIn("ai", data[0])

    def test_export_directory_creation(self) -> None:
        """Verifies export creates nested missing directories automatically."""
        nested_csv = self.out_dir / "nested" / "deep" / "results.csv"
        nested_json = self.out_dir / "nested" / "deep" / "results.json"
        export_csv([self.sample_enriched], nested_csv)
        export_json([self.sample_enriched], nested_json)

        self.assertTrue(nested_csv.exists())
        self.assertTrue(nested_json.exists())

    def test_export_polymorphism(self) -> None:
        """Verifies prepare_export_rows handles EnrichedListing, RentalListing, and dict."""
        rental = RentalListing(
            id="poly_rent",
            source="sample",
            country="Poland",
            city="Warsaw",
            title="Rental",
            url="https://example.com/poly",
            price_pln=1500.0,
            area_sqm=30.0,
            rooms=1,
            latitude=52.0,
            longitude=21.0,
            description="Poly",
            photos=[],
        )
        flat_dict = {"id": "poly_dict", "country": "Italy", "city": "Venezia", "title": "Dict", "center_dist_km": 1.0}

        rows = prepare_export_rows([self.sample_enriched, rental, flat_dict])
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]["id"], "wa_exp_01")
        self.assertEqual(rows[1]["id"], "poly_rent")
        self.assertEqual(rows[2]["id"], "poly_dict")

    def test_prepare_export_rows_type_error(self) -> None:
        """Verifies unsupported item types raise TypeError."""
        with self.assertRaises(TypeError):
            prepare_export_rows(["unsupported string"])


if __name__ == "__main__":
    unittest.main()
