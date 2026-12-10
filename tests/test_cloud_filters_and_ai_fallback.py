"""
Unit tests for cloud preferences sync, strict pre/post-geo filtering,
Gemini key rotation, and free Vision/Text multi-provider fallback.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from src.ai.ai_analyzer import AIAnalyzer
from src.ai.free_providers import FreeMultiProviderAnalyzer
from src.ai.gemini_client import GeminiClient
from src.config.user_preferences import PreferencesManager, UserPreferences
from src.export.sheets_client import SheetsClient
from src.models.listing import GeoEnrichment, MultimodalAnalysis, RentalListing


def _sample_listing(**overrides) -> RentalListing:
    base = {
        "id": "wa_strict_1",
        "source": "otodom",
        "country": "Poland",
        "city": "Warszawa",
        "title": "2 pokoje Centrum",
        "url": "https://otodom.pl/1",
        "price_pln": 4500.0,
        "area_sqm": 45.0,
        "rooms": 2,
        "latitude": 52.23,
        "longitude": 21.01,
        "description": "Mieszkanie w centrum, blisko metra.",
        "photos": [],
        "deal_type": "rent",
        "property_type": "apartment",
    }
    base.update(overrides)
    return RentalListing(**base)


class TestCloudFiltersAndAIFallback(unittest.TestCase):
    """Tests for strict cloud filtering, preferences pull, and free AI fallback."""

    def test_strict_pre_filter_enforces_exact_budget_and_polygon(self) -> None:
        prefs = UserPreferences(
            chat_id="741845719",
            city="warsaw",
            deal_type="rent",
            property_type="apartment",
            min_price=2500.0,
            max_price=4500.0,
            boundary_polygon=[
                [52.20, 20.95],
                [52.26, 20.95],
                [52.26, 21.06],
                [52.20, 21.06],
            ],
        )
        inside_ok = _sample_listing(price_pln=4500.0, latitude=52.23, longitude=21.01)
        over_one_zl = _sample_listing(price_pln=4501.0, latitude=52.23, longitude=21.01)
        outside_poly = _sample_listing(price_pln=4000.0, latitude=52.35, longitude=21.15)

        self.assertTrue(prefs.matches_pre_filter(inside_ok, strict=True))
        self.assertFalse(prefs.matches_pre_filter(over_one_zl, strict=True))
        # Legacy default strict=False keeps 15% margin compatibility
        self.assertTrue(prefs.matches_pre_filter(over_one_zl, strict=False))
        self.assertFalse(prefs.matches_pre_filter(outside_poly, strict=True))

    def test_post_geo_filter_rejects_slow_commute_and_far_supermarket(self) -> None:
        prefs = UserPreferences(
            chat_id="741845719",
            max_commute_min=25.0,
            max_supermarket_walk_min=8.0,
        )
        good_geo = GeoEnrichment(
            city_center_distance_km=4.2,
            city_center_duration_min=18.0,
            nearest_supermarket_name="Biedronka",
            nearest_supermarket_distance_m=400.0,
            nearest_supermarket_walk_min=5.0,
            transit_distance_m=200.0,
        )
        slow_commute = GeoEnrichment(
            city_center_distance_km=14.0,
            city_center_duration_min=35.0,
            nearest_supermarket_name="Biedronka",
            nearest_supermarket_distance_m=320.0,
            nearest_supermarket_walk_min=4.0,
            transit_distance_m=250.0,
        )
        far_shop = GeoEnrichment(
            city_center_distance_km=4.0,
            city_center_duration_min=15.0,
            nearest_supermarket_name="Lidl",
            nearest_supermarket_distance_m=950.0,
            nearest_supermarket_walk_min=12.0,
            transit_distance_m=180.0,
        )
        self.assertTrue(prefs.matches_post_geo_filter(good_geo))
        self.assertTrue(prefs.matches_post_geo_filter(None))
        self.assertFalse(prefs.matches_post_geo_filter(slow_commute))
        self.assertFalse(prefs.matches_post_geo_filter(far_shop))

    def test_sheets_client_pull_preferences_ignores_defaults(self) -> None:
        session = MagicMock()
        client = SheetsClient(
            webhook_url="https://script.google.com/macros/s/AKfycbTest123456/exec",
            session=session,
        )
        client._get_with_retries = MagicMock(
            return_value={
                "status": "ok",
                "preferences": {"chat_id": "741845719", "city": "warsaw", "is_default": True},
            }
        )
        self.assertIsNone(client.pull_preferences("741845719"))

        client._get_with_retries.return_value = {
            "status": "ok",
            "preferences": {
                "chat_id": "741845719",
                "city": "venezia",
                "max_price": 1200,
                "boundary_polygon": [[45.43, 12.31], [45.45, 12.31], [45.44, 12.35]],
                "is_default": False,
            },
        }
        pulled = client.pull_preferences("741845719")
        self.assertIsNotNone(pulled)
        self.assertEqual(pulled["city"], "venezia")

        with tempfile.TemporaryDirectory() as tmpdir:
            mgr = PreferencesManager(storage_path=os.path.join(tmpdir, "prefs.json"))
            updated = mgr.update_from_webapp_payload("741845719", pulled)
            self.assertEqual(updated.city, "venezia")
            self.assertTrue(updated.is_onboarded)
            self.assertEqual(len(updated.boundary_polygon or []), 3)

    def test_free_multi_provider_and_ai_analyzer_fallback(self) -> None:
        listing = _sample_listing()
        mock_json_body = json.dumps(
            {
                "base_rent": 4500,
                "admin_fee": 600,
                "estimated_utilities": 200,
                "true_total_monthly_cost": 5300,
                "renovation_grade": "Modern",
                "pet_policy": "Allowed",
                "lease_terms": "12 months",
                "red_flags": [],
                "suitability_score": 88,
                "summary": "Modern central apartment.",
                "photo_evidence": "Clean interior.",
            }
        )
        mock_resp = MagicMock(ok=True, status_code=200)
        mock_resp.json.return_value = {"choices": [{"message": {"content": mock_json_body}}]}
        mock_session = MagicMock()
        mock_session.post.return_value = mock_resp

        with patch.dict(os.environ, {"OPENROUTER_API_KEY": "sk-or-test-123"}, clear=False):
            free = FreeMultiProviderAnalyzer(session=mock_session)
            self.assertTrue(free.is_available())
            res = free.analyze_listing(listing)
            self.assertEqual(res.renovation_grade, "Modern")
            self.assertEqual(res.suitability_score, 88)
            self.assertEqual(res.true_total_monthly_cost, 5300.0)

        with patch.dict(
            os.environ,
            {"GEMINI_API_KEY": "your_gemini_api_key_here", "OPENROUTER_API_KEY": "sk-or-test-123", "MOCK_AI": "false"},
            clear=False,
        ):
            analyzer = AIAnalyzer(mock=False, fallback_on_error=True)
            self.assertEqual(analyzer.mode, "free_providers")

        # Test Gemini failure cascading to free provider then to mock
        with patch.dict(os.environ, {"GEMINI_API_KEY": "AIzaSyTestFakeKey123", "MOCK_AI": "false"}, clear=False):
            with patch("src.ai.gemini_analyzer.GeminiAnalyzer") as mock_gem_cls:
                mock_gem_inst = MagicMock()
                mock_gem_inst.analyze_listing.side_effect = RuntimeError("429 Quota exceeded")
                mock_gem_cls.return_value = mock_gem_inst

                analyzer = AIAnalyzer(mock=False, fallback_on_error=True)
                analyzer.free_analyzer = MagicMock()
                analyzer.free_analyzer.is_available.return_value = True
                expected = MultimodalAnalysis(
                    base_rent=4500.0,
                    admin_fee=0.0,
                    estimated_utilities=0.0,
                    true_total_monthly_cost=4500.0,
                    cost_breakdown={
                        "base_rent": 4500.0,
                        "admin_fee": 0.0,
                        "estimated_utilities": 0.0,
                        "true_total_monthly_cost": 4500.0,
                        "currency": "PLN",
                    },
                    renovation_grade="Good",
                    pet_policy="Allowed",
                    lease_terms="Standard",
                    red_flags=[],
                    suitability_score=81,
                    summary="OpenRouter fallback worked.",
                    photo_evidence="Checked.",
                )
                analyzer.free_analyzer.analyze_listing.return_value = expected
                out = analyzer.analyze_listing(listing)
                self.assertEqual(out.suitability_score, 81)

    def test_gemini_client_rotates_keys_on_429(self) -> None:
        class FakeClient:
            def __init__(self, api_key: str):
                self.api_key = api_key
                self.models = self

            def generate_content(self, model, contents, config):
                if self.api_key == "AIzaSyKeyOne":
                    err = RuntimeError("429 RESOURCE_EXHAUSTED quota")
                    err.code = 429
                    raise err
                return SimpleNamespace(
                    parsed=MultimodalAnalysis(
                        base_rent=3000.0,
                        admin_fee=0.0,
                        estimated_utilities=0.0,
                        true_total_monthly_cost=3000.0,
                        cost_breakdown={
                            "base_rent": 3000.0,
                            "admin_fee": 0.0,
                            "estimated_utilities": 0.0,
                            "true_total_monthly_cost": 3000.0,
                            "currency": "PLN",
                        },
                        renovation_grade="Good",
                        pet_policy="Unknown",
                        lease_terms="Standard",
                        red_flags=[],
                        suitability_score=77,
                        summary="Rotated key ok.",
                        photo_evidence="None",
                    )
                )

        with patch.dict(
            os.environ,
            {"GEMINI_API_KEY": "AIzaSyKeyOne", "GEMINI_API_KEYS": "AIzaSyKeyTwo"},
            clear=False,
        ):
            with patch("src.ai.gemini_client.genai.Client", side_effect=FakeClient):
                rl = MagicMock()
                rl.execute_with_retry.side_effect = lambda fn: fn()
                client = GeminiClient(rate_limiter=rl)
                self.assertEqual(len(client.api_keys), 2)
                parsed = client.generate_structured(["hello"], MultimodalAnalysis)
                self.assertEqual(parsed.suitability_score, 77)
                self.assertEqual(client.api_key, "AIzaSyKeyTwo")

    def test_qa_regressions_cloud_bridge_bot_and_webapp(self) -> None:
        from pathlib import Path
        from src.telegram.bot_client import TelegramBotClient

        root = Path(__file__).resolve().parent.parent
        code_gs = (root / "google_apps_script" / "code.gs").read_text(encoding="utf-8")
        self.assertIn("LockService.getScriptLock()", code_gs)
        self.assertIn("verifyTelegramInitData", code_gs)
        self.assertIn('data.indexOf(":")', code_gs)
        self.assertIn("for (let i = rows.length - 1; i >= 0; i--)", code_gs)

        api_bridge = (root / "src" / "telegram" / "webapp" / "api-bridge.js").read_text(encoding="utf-8")
        self.assertIn("isLocalHost", api_bridge)
        self.assertIn("keepalive: true", api_bridge)

        settings_html = (root / "src" / "telegram" / "webapp" / "settings.html").read_text(encoding="utf-8")
        self.assertIn("window.RentSearchAPI", settings_html)
        self.assertNotIn('fetch("/api/preferences", {\n        method: "POST"', settings_html)

        app_html = (root / "src" / "telegram" / "webapp" / "app.html").read_text(encoding="utf-8")
        self.assertIn("ignoreNextMapClick", app_html)
        self.assertIn('id="c35"', app_html)
        self.assertIn('id="s1"', app_html)
        self.assertIn("openWishlistDetail(getItemId(wishHit))", app_html)
        self.assertNotIn('localStorage.getItem("rentsearch_wishlist")', app_html)

        # Parks Russian pluralization via build_card_caption
        bot = TelegramBotClient(bot_token="123456:TEST", chat_id="741845719", mock_mode=True)
        self.assertIn("1 парк рядом", bot.build_card_caption({"title": "A", "parks_count": 1}))
        self.assertIn("2 парка рядом", bot.build_card_caption({"title": "A", "parks_count": 2}))
        self.assertIn("5 парков рядом", bot.build_card_caption({"title": "A", "parks_count": 5}))
        self.assertIn("21 парк рядом", bot.build_card_caption({"title": "A", "parks_count": 21}))

        self.assertIn("getAllPreferencesResponse", code_gs)
        self.assertIn("LAST_SCAN_TRIGGER_TS", code_gs)
        self.assertIn("perTab", code_gs)
        self.assertIn("applyItalyFixerPreset", app_html)
        self.assertIn("applyVenetoAirportZone", app_html)

    def test_italy_fixer_upper_corridor_buffer_legal_and_post_ai_filters(self) -> None:
        from src.scrapers.immobiliare import ImmobiliareScraper
        from src.scrapers.idealista import IdealistaScraper
        from src.scrapers.subito import SubitoScraper

        prefs = UserPreferences(
            chat_id="888000111",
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

        # 1. Accepted: Casa indipendente in Quinto di Treviso at 109,000 EUR (within 10% negotiation buffer), Da ristrutturare, Libero al rogito
        ok_house = _sample_listing(
            id="it_ok_1",
            source="immobiliare",
            country="Italy",
            city="Quinto di Treviso",
            title="Casa indipendente da ristrutturare",
            url="https://immobiliare.it/1",
            price_pln=None,
            price_eur=109000.0,
            latitude=45.647,
            longitude=12.164,
            deal_type="buy",
            property_type="house",
            description="Casa indipendente con giardino vicino aeroporto Treviso, libero al rogito, da ristrutturare.",
        )
        self.assertTrue(prefs.matches_pre_filter(ok_house, strict=True))

        # 2. Rejected by 10% buffer ceiling (111,000 > 110,000)
        over_buf = ok_house.model_copy(update={"price_eur": 111000.0})
        self.assertFalse(prefs.matches_pre_filter(over_buf, strict=True))

        # 3. Accepted corridor towns: Tessera, Favaro Veneto, Mogliano Veneto, Mestre, Treviso
        for town in ("Tessera", "Favaro Veneto", "Mogliano Veneto", "Mestre", "Treviso"):
            town_item = ok_house.model_copy(update={"city": town, "price_eur": 98000.0, "title": "Terratetto da ristrutturare"})
            self.assertTrue(prefs.matches_pre_filter(town_item, strict=True), f"Expected corridor match for {town}")

        # 4. Rejected by Locato / A reddito (occupied) & Nuda proprietà
        occupied = ok_house.model_copy(update={"description": "Porzione di casa a reddito locato con inquilino fino 2028."})
        nuda = ok_house.model_copy(update={"title": "Rustico nuda proprietà a Mogliano Veneto"})
        turnkey = ok_house.model_copy(
            update={
                "title": "Porzione di casa nuova costruzione chiavi in mano",
                "description": "Immobile nuovo chiavi in mano, impianti certificati.",
            }
        )
        apt_only = ok_house.model_copy(
            update={
                "title": "Appartamento bilocale da ristrutturare",
                "description": "Appartamento al secondo piano da ristrutturare.",
            }
        )
        self.assertFalse(prefs.matches_pre_filter(occupied, strict=True))
        self.assertFalse(prefs.matches_pre_filter(nuda, strict=True))
        self.assertFalse(prefs.matches_pre_filter(turnkey, strict=True))
        self.assertFalse(prefs.matches_pre_filter(apt_only, strict=True))

        # 5. Auctions allowed when include_auctions=True, excluded when False
        auction = ok_house.model_copy(update={"title": "Asta giudiziaria - Casa indipendente da ristrutturare"})
        self.assertTrue(prefs.matches_pre_filter(auction, strict=True))
        no_auction_prefs = prefs.model_copy(update={"include_auctions": False})
        self.assertFalse(no_auction_prefs.matches_pre_filter(auction, strict=True))

        # 6. Post-AI filter rejects Luxury/Modern when needs_renovation requested, keeps Needs Renovation
        ai_renov = MultimodalAnalysis(
            base_rent=98000.0,
            true_total_monthly_cost=98000.0,
            renovation_grade="Needs Renovation",
            pet_policy="Unknown",
            lease_terms="Libero al rogito",
            red_flags=[],
            suitability_score=84,
            summary="Da ristrutturare.",
        )
        ai_lux = ai_renov.model_copy(update={"renovation_grade": "Luxury"})
        self.assertTrue(prefs.matches_post_ai_filter(ok_house, ai_renov))
        self.assertFalse(prefs.matches_post_ai_filter(ok_house, ai_lux))

        # 7. Italian scraper URL parameterization with Treviso/Veneto + max_price
        subito_house_url = SubitoScraper().build_url("buy", "house", "treviso", 110000)
        self.assertIn("prezzoMassimo=110000", ImmobiliareScraper().build_url("buy", "house", "treviso-provincia", 110000))
        self.assertIn("con-prezzo_110000", IdealistaScraper().build_url("buy", "house", "treviso-provincia", 110000))
        self.assertIn("pe=110000", subito_house_url)
        self.assertIn("ville-singole-e-a-schiera", subito_house_url)
        self.assertNotIn("/case/", subito_house_url)

        # 8. Bare land plots are rejected while rustico with house structure is accepted
        bare_land = ok_house.model_copy(
            update={
                "title": "Terreno edificabile 600 mq a Treviso",
                "description": "Lotto edificabile zona residenziale vicino aeroporto.",
            }
        )
        hist_rustico = ok_house.model_copy(
            update={
                "title": "Porzione di rustico storico da ristrutturare",
                "description": "Porzione di rustico con scoperto privato, libero al rogito.",
            }
        )
        self.assertFalse(prefs.matches_pre_filter(bare_land, strict=True))
        self.assertTrue(prefs.matches_pre_filter(hist_rustico, strict=True))

        # 9. Auto-promote apartment -> house when house subtypes are selected
        mismatched = UserPreferences(
            chat_id="888000112",
            city="treviso_mestre",
            deal_type="buy",
            property_type="apartment",
            property_subtypes=["casa_indipendente"],
        )
        self.assertEqual(mismatched.property_type, "house")

        # 10. GeoEnricher routes Quinto di Treviso to Treviso Center (< 15 min commute)
        from src.enrichment.geo_enricher import GeoEnricher
        ge = GeoEnricher(offline_mode=True)
        geo_quinto = ge.enrich_listing(ok_house)
        self.assertLess(geo_quinto.city_center_duration_min, 15.0)

    def test_sheets_client_pull_all_preferences_and_payload_fields(self) -> None:
        client = SheetsClient(webhook_url="https://script.google.com/macros/s/AKfycbTest123456/exec")
        client._get_with_retries = MagicMock(
            return_value={
                "status": "ok",
                "preferences_list": [
                    {"chat_id": "741845719", "city": "warsaw", "deal_type": "rent", "is_default": False},
                    {
                        "chat_id": "888000111",
                        "city": "treviso_mestre",
                        "deal_type": "buy",
                        "property_type": "house",
                        "max_price": 100000,
                        "negotiation_buffer_pct": 10,
                        "condition_filter": "needs_renovation",
                        "free_only": True,
                        "exclude_occupied": True,
                        "exclude_nuda_proprieta": True,
                        "include_auctions": True,
                        "is_default": False,
                    },
                ],
            }
        )
        all_p = client.pull_all_preferences()
        self.assertEqual(len(all_p), 2)
        with tempfile.TemporaryDirectory() as tmpdir:
            mgr = PreferencesManager(storage_path=os.path.join(tmpdir, "prefs.json"))
            p2 = mgr.update_from_webapp_payload("888000111", all_p[1])
            self.assertEqual(p2.country, "italy")
            self.assertEqual(p2.currency, "EUR")
            self.assertEqual(p2.negotiation_buffer_pct, 10.0)
            self.assertTrue(p2.exclude_nuda_proprieta)
            self.assertEqual(p2.condition_filter, "needs_renovation")

    def test_daily_quota_fast_fail_model_cascade_and_exhausted_skip(self) -> None:
        from src.ai.rate_limiter import RateLimiter, is_daily_quota_error

        rl = RateLimiter(min_interval_sec=0.0, max_retries=4, base_backoff_sec=5.0)
        daily_exc = RuntimeError(
            "429 RESOURCE_EXHAUSTED GenerateRequestsPerDayPerProjectPerModel-FreeTier free_tier_requests limit: 20"
        )
        self.assertTrue(is_daily_quota_error(daily_exc))
        self.assertFalse(rl._is_retryable_error(daily_exc))

        calls: list[str] = []

        class CascadeFakeClient:
            def __init__(self, api_key: str):
                self.models = self

            def generate_content(self, model, contents, config):
                calls.append(model)
                if model == "gemini-3.5-flash":
                    raise daily_exc
                return SimpleNamespace(
                    parsed=MultimodalAnalysis(
                        base_rent=90000.0,
                        true_total_monthly_cost=90000.0,
                        renovation_grade="Needs Renovation",
                        pet_policy="Unknown",
                        lease_terms="Libero",
                        red_flags=[],
                        suitability_score=80,
                        summary="Cascade worked without sleeping.",
                    )
                )

        with patch.dict(os.environ, {"GEMINI_API_KEY": "AIzaSySingleKeyOnly1234", "GEMINI_API_KEYS": ""}, clear=False):
            with patch("src.ai.gemini_client.genai.Client", side_effect=CascadeFakeClient):
                client = GeminiClient(api_key="AIzaSySingleKeyOnly1234", rate_limiter=rl)
                out1 = client.generate_structured(["hi"], MultimodalAnalysis)
                out2 = client.generate_structured(["hi2"], MultimodalAnalysis)
                self.assertEqual(out1.suitability_score, 80)
                self.assertEqual(out2.suitability_score, 80)
                # Second call skips exhausted gemini-3.5-flash immediately in 0ms
                self.assertEqual(calls, ["gemini-3.5-flash", "gemini-2.5-flash", "gemini-2.5-flash"])

    def test_sheets_client_sync_chunks_batches_of_15(self) -> None:
        items = [
            _sample_listing(id=f"batch_{i}", country="Italy", city="Treviso", price_pln=None, price_eur=95000.0, deal_type="buy", property_type="house")
            for i in range(35)
        ]
        client = SheetsClient(webhook_url="https://script.google.com/macros/s/AKfycbTest123456/exec")
        chunk_sizes: list[int] = []

        def fake_post(payload):
            n = len(payload.get("items", []))
            chunk_sizes.append(n)
            return {"status": "success", "rows_added": n}

        client._post_with_retries = MagicMock(side_effect=fake_post)
        res = client.sync(items)
        self.assertEqual(chunk_sizes, [15, 15, 5])
        self.assertEqual(res["status"], "success")
        self.assertEqual(res["total_synced"], 35)


if __name__ == "__main__":
    unittest.main()
