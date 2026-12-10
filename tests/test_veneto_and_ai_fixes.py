"""
Regression tests for Veneto / Italy BUY fixes, flat-dict Sheets Geo/AI preservation,
MockAI BUY scoring & renovation grading, scam warning calibration, supermarket fallbacks,
and strict corridor profile selection in main.py.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import main as rentsearch_main
from src.ai.mock_analyzer import MockAIAnalyzer
from src.config.user_preferences import PreferencesManager, UserPreferences, classify_listing_flags
from src.enrichment.geo_enricher import GeoEnricher
from src.enrichment.overpass_client import OverpassClient
from src.export.sheets_client import SheetsClient
from src.models.listing import MultimodalAnalysis, RentalListing, detect_scam_warnings
from src.scrapers.subito import SubitoScraper, _is_non_residential_or_land


class TestVenetoAndAIFixes(unittest.TestCase):
    """Regression suite covering real production bugs reported on Italy cards."""

    def test_sheets_client_preserves_geo_and_ai_from_flat_db_dict(self) -> None:
        """Flat SQLite-like dicts must reconstruct GeoEnrichment and MultimodalAnalysis."""
        flat = {
            "id": "subito_669722513",
            "source": "subito",
            "country": "Italy",
            "city": "Mogliano Veneto",
            "title": "Casa indipendente da ristrutturare",
            "url": "https://www.subito.it/annunci/669722513.htm",
            "price_eur": 89000.0,
            "effective_price": 89000.0,
            "currency": "EUR",
            "admin_fee": 0.0,
            "area_sqm": 130.0,
            "rooms": 4,
            "latitude": 45.5614,
            "longitude": 12.2356,
            "deal_type": "buy",
            "property_type": "house",
            "photos_json": json.dumps(["https://images.sbito.it/api/v1/test.jpg"]),
            "center_dist_km": 11.4,
            "center_duration_min": 16.5,
            "transit_duration_min": 25.0,
            "supermarket_name": "Conad / Alì (Treviso)",
            "supermarket_walk_min": 4.2,
            "parks_count": 3,
            "schools_count": 4,
            "transit_dist_m": 180.0,
            "hazard_flags": "None",
            "suitability_score": 81,
            "renovation_grade": "Needs Renovation",
            "pet_policy": "Unknown",
            "true_monthly_cost": 89000.0,
            "lease_terms": "Vendita — Libero al rogito",
            "ai_summary": "Mogliano Veneto: дом на продажу, требует ремонта.",
        }

        client = SheetsClient(webhook_url="https://script.google.com/macros/s/fake/exec")
        parts = client.partition_listings([flat])
        self.assertIn("Italy (Venezia)", parts)
        _, items = parts["Italy (Venezia)"]
        self.assertEqual(len(items), 1)

        serialized = client.serialize_listing(items[0])
        self.assertEqual(serialized["suitability_score"], 81)
        self.assertEqual(serialized["ai_fit_score"], 81)
        self.assertEqual(serialized["renovation_grade"], "Needs Renovation")
        self.assertEqual(serialized["center_duration_min"], 16.5)
        self.assertEqual(serialized["transit_duration_min"], 25.0)
        self.assertEqual(serialized["supermarket_name"], "Conad / Alì (Treviso)")
        self.assertEqual(serialized["supermarket_walk_min"], 4.2)
        self.assertEqual(serialized["parks_count"], 3)
        self.assertEqual(serialized["photos"], ["https://images.sbito.it/api/v1/test.jpg"])

    def test_mock_ai_buy_da_demolire_per_nuova_villa_not_modern_and_fair_score(self) -> None:
        """
        A BUY listing 'Case da demolire per nuova villa' at 59,000 EUR / 260 m2 must:
        - NOT be graded Modern because of 'nuova villa' -> must be Needs Renovation
        - NOT add fake rent utilities/admin fee -> true_total == 59000.0
        - NOT score 0 -> fair value BUY score >= 65
        """
        listing = RentalListing(
            id="subito_demolire_test",
            source="subito",
            country="Italy",
            city="Treviso",
            title="Case da demolire per nuova villa - RIF 83",
            url="https://www.subito.it/annunci/9990001.htm",
            price_eur=59000.0,
            area_sqm=260.0,
            rooms=4,
            latitude=45.647,
            longitude=12.164,
            description="Casa indipendente da demolire e ricostruire con scoperto privato.",
            deal_type="buy",
            property_type="house",
        )
        ai = MockAIAnalyzer().analyze_listing(listing)
        self.assertEqual(ai.renovation_grade, "Needs Renovation")
        self.assertEqual(ai.admin_fee, 0.0)
        self.assertEqual(ai.estimated_utilities, 0.0)
        self.assertEqual(ai.true_total_monthly_cost, 59000.0)
        self.assertGreaterEqual(ai.suitability_score, 65)
        self.assertIn("Цена объекта", ai.summary)

    def test_scam_warnings_allow_affordable_veneto_fixer_uppers(self) -> None:
        """227-647 EUR/m2 Italian fixer-uppers must NOT trigger false low-price scam alerts."""
        for title, area, price in [
            ("MIRA VILLA OTTOCENTESCA da ristrutturare", 170.0, 110000.0),
            ("Porzione di villa bifamiliare da sistemare", 250.0, 110000.0),
            ("Case da demolire per nuova villa", 260.0, 59000.0),
            ("VILLA A SCHIERA", 120.0, 75000.0),
        ]:
            warns = detect_scam_warnings({
                "title": title,
                "description": "Casa indipendente libera al rogito.",
                "country": "Italy",
                "deal_type": "buy",
                "area_sqm": area,
                "price_eur": price,
            })
            self.assertEqual(warns, [], msg=f"Unexpected warnings for {title}: {warns}")

        # Truly absurd < 80 EUR/m2 must still warn
        absurd = detect_scam_warnings({
            "title": "Casa indipendente da ristrutturare",
            "description": "",
            "country": "Italy",
            "deal_type": "buy",
            "area_sqm": 200.0,
            "price_eur": 1000.0,
        })
        self.assertTrue(len(absurd) >= 1)

    def test_subito_corridor_no_province_fallback_and_accurate_coords(self) -> None:
        """Subito treviso_mestre must query corridor towns only and geocode Scorzè accurately (not Venice Island)."""
        called_urls = []

        class FakeResp:
            def __init__(self, url: str) -> None:
                self.status_code = 200
                payload = {
                    "props": {
                        "pageProps": {
                            "initialState": {
                                "items": {
                                    "originalList": [
                                        {
                                            "urn": "id:ad:subito:123456",
                                            "subject": "Rustico da ristrutturare a Scorzè",
                                            "urls": {"default": "https://www.subito.it/annunci/123456.htm"},
                                            "features": {
                                                "/price": {"values": [{"key": "68000"}]},
                                                "/size": {"values": [{"key": "150"}]},
                                                "/room": {"values": [{"key": "4"}]},
                                            },
                                            "geo": {"town": {"value": "Scorze'"}},
                                            "images": [],
                                            "body": "Libero subito, da ristrutturare.",
                                        }
                                    ]
                                }
                            }
                        }
                    }
                }
                self.text = f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(payload)}</script>'

        scraper = SubitoScraper()
        scraper._request = lambda url: (called_urls.append(url), FakeResp(url))[1]
        items = scraper._scrape_live(limit=20, deal_type="buy", property_type="house", city="treviso_mestre", max_price=110000)

        self.assertTrue(len(called_urls) >= 1)
        self.assertFalse(
            any(
                "/ville-singole-e-a-schiera/venezia/?" in u
                or "/ville-singole-e-a-schiera/treviso/?" in u
                for u in called_urls
            )
        )
        self.assertTrue(len(items) >= 1)
        # Scorzè is inland ~45.573, 12.109 — NOT Venice Island (45.4419, 12.3197)
        self.assertAlmostEqual(items[0].latitude, 45.573, delta=0.05)

    def test_geo_supermarket_fallback_never_cannaregio_in_treviso_or_scorze(self) -> None:
        """Treviso / Quinto / Scorzè coordinates must never report Coop (Cannaregio) or Coop (Venezia)."""
        enricher = GeoEnricher(offline_mode=True)
        for lat, lon in [(45.573, 12.109), (45.647, 12.164), (45.6669, 12.243)]:
            sm_name, _, _ = enricher._local_supermarket_estimate(lat, lon, "Italy")
            self.assertNotIn("Cannaregio", sm_name)
            self.assertNotIn("Venezia", sm_name)

        mock_ovp = OverpassClient(mock_mode=True).get_amenities(45.573, 12.109, country="italy")
        self.assertNotIn("Cannaregio", mock_ovp.nearest_supermarket.name)

    def test_blank_admin_profile_does_not_bypass_specific_italy_user_filter(self) -> None:
        """Blank all/all/all admin profile must NOT override Tatiana's strict Veneto buy profile."""
        admin_blank = UserPreferences(chat_id="741845719", city="all", deal_type="all", property_type="all")
        tatiana = UserPreferences(
            chat_id="507162013",
            city="treviso_mestre",
            country="italy",
            currency="EUR",
            deal_type="buy",
            property_type="house",
            max_price=100000.0,
            negotiation_buffer_pct=10.0,
            boundary_polygon=[
                [45.69, 12.12],
                [45.69, 12.38],
                [45.47, 12.38],
                [45.47, 12.12],
            ],
        )
        selected = rentsearch_main._select_matching_prefs("Italy", "EUR", [admin_blank, tatiana], "treviso_mestre")
        self.assertEqual([p.chat_id for p in selected], ["507162013"])

    def test_per_user_scheduled_cadence_and_last_scan_persistence(self) -> None:
        """is_due_for_scheduled_scan honors 0 (manual), 1h, 2h, 4h, 24h and update_from_webapp_payload preserves last_scan_at."""
        now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)
        # 0h = manual only -> never due
        p_manual = UserPreferences(chat_id="1", schedule_interval_hours=0, last_scan_at=None)
        self.assertFalse(p_manual.is_due_for_scheduled_scan(now))

        # Never scanned -> due
        p_new = UserPreferences(chat_id="2", schedule_interval_hours=4, last_scan_at=None)
        self.assertTrue(p_new.is_due_for_scheduled_scan(now))

        # Scanned 1h50m ago with 2h interval -> not due; 1h56m ago (within 5m cron jitter) -> due
        p_2h_wait = UserPreferences(chat_id="3", schedule_interval_hours=2, last_scan_at=(now - timedelta(minutes=110)).isoformat())
        self.assertFalse(p_2h_wait.is_due_for_scheduled_scan(now))
        p_2h_due = UserPreferences(chat_id="4", schedule_interval_hours=2, last_scan_at=(now - timedelta(minutes=116)).isoformat())
        self.assertTrue(p_2h_due.is_due_for_scheduled_scan(now))

        # Scanned 10h ago with 24h interval -> not due; 24h ago -> due
        p_24_wait = UserPreferences(chat_id="5", schedule_interval_hours=24, last_scan_at=(now - timedelta(hours=10)).isoformat())
        self.assertFalse(p_24_wait.is_due_for_scheduled_scan(now))
        p_24_due = UserPreferences(chat_id="6", schedule_interval_hours=24, last_scan_at=(now - timedelta(hours=24)).isoformat())
        self.assertTrue(p_24_due.is_due_for_scheduled_scan(now))

        # Cloud payload pull without last_scan_at must NOT wipe existing last_scan_at
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            mgr = PreferencesManager(storage_path=Path(td) / "prefs.json")
            u = UserPreferences(chat_id="507162013", city="treviso_mestre", last_scan_at=now.isoformat())
            mgr.save_user_preferences(u)
            updated = mgr.update_from_webapp_payload("507162013", {"city": "treviso_mestre", "max_price": 100000})
            self.assertEqual(updated.last_scan_at, now.isoformat())

    def test_scheduled_flag_skips_when_no_user_is_due(self) -> None:
        """main --scheduled skips scrapers cleanly when all users were recently scanned."""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            td_path = Path(td)
            mgr = PreferencesManager(storage_path=td_path / "user_preferences.json")
            recent = datetime.now(timezone.utc).isoformat()
            mgr.save_user_preferences(
                UserPreferences(chat_id="507162013", city="treviso_mestre", schedule_interval_hours=4, last_scan_at=recent)
            )
            with patch.object(rentsearch_main.SheetsClient, "pull_all_preferences", return_value=[]):
                with patch.object(rentsearch_main.SheetsClient, "pull_preferences", return_value=None):
                    args = rentsearch_main.parse_args([
                        "--live",
                        "--scheduled",
                        "--no-telegram",
                        "--no-sync-sheets",
                        "--data-dir", str(td_path),
                    ])
                    res = rentsearch_main.run_pipeline(args)
                    self.assertEqual(res["status"], "skipped_not_due")
                    self.assertEqual(res["raw_count"], 0)

    def test_bare_land_sheds_and_wrong_country_strictly_rejected(self) -> None:
        """All bare-land plots, sheds, and wrong-country listings must be dropped while real houses/rustici pass."""
        tatiana = UserPreferences(
            chat_id="507162013",
            city="treviso_mestre",
            country="italy",
            currency="EUR",
            deal_type="buy",
            property_type="house",
            max_price=100000.0,
            negotiation_buffer_pct=10.0,
            property_subtypes=["casa_indipendente", "rustico", "porzione", "terratetto"],
            condition_filter="needs_renovation",
            free_only=True,
            exclude_occupied=True,
            exclude_nuda_proprieta=True,
            include_auctions=True,
        )
        bad_cases = [
            ("TERRENO A VENEZIA", "Terreno agricolo ideale per progetto", "https://www.subito.it/terreni-e-rustici/terreno-a-venezia-1.htm"),
            ("TESSERA - CA'NOGHERA TETTOIA SU LOTTO DI 1100 MQ.", "Open storage shed on plot", "https://www.subito.it/terreni-e-rustici/tessera-2.htm"),
            ("Rif.4976| area edificabile venezia", "Possibilità di costruire villa singola", "https://www.subito.it/terreni-e-rustici/area-3.htm"),
            ("Terreno edificabile di mq. 750 ca.", "Ideale per villa o bifamiliare", "https://www.subito.it/terreni-e-rustici/terreno-4.htm"),
            ("Lotto edificabile in bella zona", "Adatto per casa indipendente", "https://www.subito.it/terreni-e-rustici/lotto-5.htm"),
            ("Terreno a Quinto di Treviso (TV) - Santa Cristina", "Progetto approvato villa", "https://www.subito.it/terreni-e-rustici/terreno-6.htm"),
            ("Costruisci la tua casa indipendente nel verde", "Lotto con progetto", "https://www.subito.it/terreni-e-rustici/costruisci-7.htm"),
            ("CASA DI GRANDE TERRENO EDIFICABILE IN ROMANIA", "Casa situata in Romania", "https://www.subito.it/terreni-e-rustici/romania-8.htm"),
            ("TER. RESIDENZIALE A TREVISO", "Terreno residenziale", "https://www.subito.it/terreni-e-rustici/ter-9.htm"),
            ("TER. RESIDENZIALE A PREGANZIOL", "Lottizzazione residenziale", "https://www.subito.it/terreni-e-rustici/ter-10.htm"),
        ]
        for title, desc, url in bad_cases:
            self.assertTrue(_is_non_residential_or_land(title, desc, url, "house"), msg=f"Scraper failed to reject: {title}")
            item = {
                "id": "t_bad",
                "country": "Italy",
                "city": "Treviso",
                "title": title,
                "description": desc,
                "url": url,
                "price_eur": 70000.0,
                "currency": "EUR",
                "area_sqm": 600.0,
                "deal_type": "buy",
                "property_type": "house",
                "latitude": 45.65,
                "longitude": 12.24,
            }
            self.assertFalse(tatiana.matches_pre_filter(item, strict=True), msg=f"Pre-filter failed to reject: {title}")

        good_cases = [
            ("Porzione di rustico storico immerso nel verde", "Da ristrutturare, libero subito", "https://www.subito.it/terreni-e-rustici/porzione-1.htm"),
            ("RUSTICO A MOGLIANO VENETO", "Rustico indipendente da ristrutturare", "https://www.subito.it/terreni-e-rustici/rustico-2.htm"),
            ("Lotto con rustico", "Rustico su due livelli da ristrutturare", "https://www.subito.it/terreni-e-rustici/lotto-con-rustico-3.htm"),
            ("RUSTICO A PREGANZIOL", "Storico rustico da sistemare", "https://www.subito.it/terreni-e-rustici/rustico-4.htm"),
            ("Casa di testa da ristrutturare in campagna", "Porzione indipendente libera al rogito", "https://www.subito.it/ville-singole-e-a-schiera/casa-5.htm"),
        ]
        for title, desc, url in good_cases:
            self.assertFalse(_is_non_residential_or_land(title, desc, url, "house"), msg=f"Scraper falsely rejected: {title}")
            item = {
                "id": "t_good",
                "country": "Italy",
                "city": "Treviso",
                "title": title,
                "description": desc,
                "url": url,
                "price_eur": 95000.0,
                "currency": "EUR",
                "area_sqm": 130.0,
                "deal_type": "buy",
                "property_type": "house",
                "latitude": 45.65,
                "longitude": 12.24,
            }
            self.assertTrue(tatiana.matches_pre_filter(item, strict=True), msg=f"Pre-filter falsely rejected: {title}")

        # Post-AI safety net catches misleading AI summary about building plot / shed
        fake_listing = RentalListing(
            id="ai_plot_test",
            source="subito",
            country="Italy",
            city="Treviso",
            title="Occasione unica in zona verde",
            url="https://www.subito.it/ville-singole-e-a-schiera/123.htm",
            price_eur=70000.0,
            area_sqm=500.0,
            rooms=2,
            latitude=45.65,
            longitude=12.24,
            deal_type="buy",
            property_type="house",
        )
        ai_plot = MultimodalAnalysis(
            base_rent=70000.0,
            true_total_monthly_cost=70000.0,
            renovation_grade="Needs Renovation",
            pet_policy="Unknown",
            lease_terms="Vendita",
            red_flags=["Bare Land / Non-Residential Plot"],
            suitability_score=15,
            summary="This property is an empty building plot with no habitable structure.",
        )
        self.assertFalse(tatiana.matches_post_ai_filter(fake_listing, ai_plot))


if __name__ == "__main__":
    unittest.main()
