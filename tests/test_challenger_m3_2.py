"""
Empirical Challenger Test Suite for Milestone 3 (M3.2)
Adversarial stress-testing of Multimodal AI Analysis for RentSearch:
1. Determinism Stress (100 Iterations) on Warsaw Sample 01 and Venezia Sample 02
2. Pathological & Malicious Image Inputs (Corrupted bytes, 10k x 10k pixels, Truncated files, HTML/JSON non-images, Timeouts)
3. Extreme Listing Inputs (Zero/sub-zero area, Empty description, Massive 10M PLN rent, Mixed multilingual, Pathological text)
4. AI Analyzer Automatic Fallback (Simulated 429 Quota Exhaustion, 503 ServerError, Timeouts, Batch resilience)
5. Gemini Parser Sanitization & Financial Math Reconciliation
"""

import io
import json
import logging
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests
from PIL import Image

from src.ai.ai_analyzer import AIAnalyzer
from src.ai.gemini_analyzer import (
    GeminiAnalyzer,
    build_listing_prompt,
    parse_gemini_analysis_response,
)
from src.ai.image_handler import ImageHandler
from src.ai.mock_analyzer import MockAIAnalyzer
from src.models.listing import (
    CostBreakdown,
    MultimodalAnalysis,
    PetPolicy,
    RentalListing,
    RenovationGrade,
)


class TestChallengerDeterminism(unittest.TestCase):
    """Stress-test determinism across 100 sequential iterations."""

    @classmethod
    def setUpClass(cls):
        wa_data = json.loads(Path("data/sample_listings_warsaw.json").read_text(encoding="utf-8"))
        ve_data = json.loads(Path("data/sample_listings_venezia.json").read_text(encoding="utf-8"))
        cls.wa_listing_01 = RentalListing.model_validate(wa_data[0])
        cls.ve_listing_02 = RentalListing.model_validate(ve_data[1])

    def test_determinism_100_runs_warsaw_sample_01(self):
        """100 sequential executions on Warsaw sample 01 produce 100% bit-for-bit identical dicts."""
        analyzer = MockAIAnalyzer()
        baseline = analyzer.analyze_listing(self.wa_listing_01).model_dump()

        for i in range(100):
            current = analyzer.analyze_listing(self.wa_listing_01).model_dump()
            self.assertEqual(
                baseline,
                current,
                f"Determinism violation at Warsaw run {i + 1}/100",
            )

    def test_determinism_100_runs_venezia_sample_02(self):
        """100 sequential executions on Venezia sample 02 produce 100% bit-for-bit identical dicts."""
        analyzer = MockAIAnalyzer()
        baseline = analyzer.analyze_listing(self.ve_listing_02).model_dump()

        for i in range(100):
            current = analyzer.analyze_listing(self.ve_listing_02).model_dump()
            self.assertEqual(
                baseline,
                current,
                f"Determinism violation at Venezia run {i + 1}/100",
            )

    def test_determinism_100_runs_ai_analyzer_facade(self):
        """100 sequential executions through AIAnalyzer(mock=True) facade are 100% identical."""
        facade = AIAnalyzer(mock=True)
        baseline = facade.analyze_listing(self.wa_listing_01).model_dump()

        for i in range(100):
            current = facade.analyze_listing(self.wa_listing_01).model_dump()
            self.assertEqual(
                baseline,
                current,
                f"Facade determinism violation at run {i + 1}/100",
            )


class TestChallengerPathologicalImages(unittest.TestCase):
    """Stress-test ImageHandler with hostile, corrupted, oversized, and pathological inputs."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.handler = ImageHandler(cache_dir=self.temp_dir.name, timeout=1.0, max_images=4)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_corrupted_random_bytes(self):
        """Random unparseable garbage bytes return None without raising uncaught exceptions."""
        corrupt_payloads = [
            b"\x00\xff\xaa\xbb\xcc\xdd\xee",
            b"NOT_AN_IMAGE_FILE_AT_ALL",
            b"\xff\xd8\xff\x00corrupted_truncated_jpeg_header",
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDRcorrupted",
            b"",
        ]
        for idx, payload in enumerate(corrupt_payloads):
            # Test via direct normalizer
            res = self.handler._normalize_and_resize(payload)
            self.assertIsNone(res, f"Expected None for corrupt payload {idx}")

            # Test via local file path
            p = Path(self.temp_dir.name) / f"corrupt_{idx}.jpg"
            p.write_bytes(payload)
            res_file = self.handler.get_image(str(p))
            self.assertIsNone(res_file, f"Expected None for corrupt file {idx}")

    def test_extremely_large_image_10000x10000(self):
        """10,000 x 10,000 pixel image is handled defensively without crashing the process."""
        img = Image.new("RGB", (10000, 10000), color=(100, 150, 200))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=20)
        huge_bytes = buf.getvalue()

        # Should downscale to max 1280px without unhandled exception
        result = self.handler._normalize_and_resize(huge_bytes)
        self.assertIsNotNone(result)
        out_bytes, mime = result
        self.assertEqual(mime, "image/jpeg")

        with Image.open(io.BytesIO(out_bytes)) as out_img:
            self.assertLessEqual(max(out_img.size), 1280)
            self.assertEqual(out_img.size, (1280, 1280))

    def test_decompression_bomb_caught_defensively(self):
        """Pillow DecompressionBombError is caught and handled returning None."""
        with patch("src.ai.image_handler.Image.open") as mock_open:
            from PIL import Image as PILImage
            mock_open.side_effect = getattr(PILImage, "DecompressionBombError", Exception)("Decompression bomb DOS attack")
            res = self.handler._normalize_and_resize(b"fake_huge_image_data")
            self.assertIsNone(res)

    def test_truncated_image_file(self):
        """Truncated JPEG byte stream returns None gracefully."""
        img = Image.new("RGB", (500, 500), color=(50, 60, 70))
        buf = io.BytesIO()
        img.save(buf, format="JPEG")
        full_bytes = buf.getvalue()

        for ratio in [0.1, 0.3, 0.5, 0.8]:
            cut = int(len(full_bytes) * ratio)
            truncated = full_bytes[:cut]
            res = self.handler._normalize_and_resize(truncated)
            # Depending on Pillow version, truncated may be rejected or partially read;
            # Crucially: it must NEVER raise an uncaught exception
            self.assertTrue(res is None or isinstance(res[0], bytes))

    @patch("src.ai.image_handler.requests.get")
    def test_non_image_url_html_payload(self, mock_get):
        """Remote URL returning HTML page (e.g. Cloudflare captcha / 200 OK) returns None."""
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.content = b"<!DOCTYPE html><html><body>Error 404 / Bot challenge</body></html>"
        mock_get.return_value = mock_resp

        res = self.handler.get_image("https://example.com/blocked_listing.jpg")
        self.assertIsNone(res)

    @patch("src.ai.image_handler.requests.get")
    def test_non_image_url_json_payload(self, mock_get):
        """Remote URL returning JSON response (e.g. API error) returns None."""
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.content = b'{"status": "error", "message": "Access restricted"}'
        mock_get.return_value = mock_resp

        res = self.handler.get_image("https://example.com/api/photo")
        self.assertIsNone(res)

    @patch("src.ai.image_handler.requests.get")
    def test_server_http_errors_500_502_503_403(self, mock_get):
        """HTTP error statuses return None gracefully."""
        for code in [400, 403, 404, 500, 502, 503]:
            mock_resp = MagicMock()
            mock_resp.status_code = code
            mock_resp.content = b"Server error"
            mock_get.return_value = mock_resp

            res = self.handler.get_image(f"https://example.com/photo_{code}.jpg")
            self.assertIsNone(res)

    @patch("src.ai.image_handler.requests.get")
    def test_slow_endpoint_timeout_exceeding_threshold(self, mock_get):
        """Requests timeout returns None gracefully without hanging."""
        mock_get.side_effect = requests.exceptions.Timeout("Connection timed out after 3.0s")

        t0 = time.time()
        res = self.handler.get_image("https://example.com/super_slow.jpg")
        self.assertIsNone(res)
        self.assertLess(time.time() - t0, 1.0)

    @patch("src.ai.image_handler.requests.get")
    def test_oversized_payload_exceeding_10mb(self, mock_get):
        """Images exceeding 10 MB limit are rejected by _fetch_raw."""
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.content = b"X" * (11 * 1024 * 1024)  # 11 MB
        mock_get.return_value = mock_resp

        res = self.handler.get_image("https://example.com/huge_11mb.jpg")
        self.assertIsNone(res)

    @patch("src.ai.image_handler.requests.get")
    def test_fallback_to_text_only_when_all_photos_fail(self, mock_get):
        """When all listing photos are unretrievable, pipeline falls back to text-only analysis."""
        mock_get.side_effect = requests.exceptions.ConnectionError("DNS failure")

        listing = RentalListing(
            id="fail_photos_01",
            source="test",
            country="Poland",
            city="Warsaw",
            title="Mieszkanie z niedostępnymi zdjęciami",
            url="https://example.com/l/1",
            price_pln=3500.0,
            area_sqm=45.0,
            rooms=2,
            latitude=52.23,
            longitude=21.01,
            description="Opis lokalu z 4 uszkodzonymi zdjęciami.",
            photos=[
                "https://broken.domain/img1.jpg",
                "https://broken.domain/img2.jpg",
                "https://broken.domain/img3.jpg",
                "https://broken.domain/img4.jpg",
            ],
        )

        parts = self.handler.prepare_genai_parts(listing.photos)
        self.assertEqual(parts, [])

        # MockAIAnalyzer handles it seamlessly
        mock_res = MockAIAnalyzer().analyze_listing(listing)
        self.assertIsInstance(mock_res, MultimodalAnalysis)
        self.assertIn("Wizualna weryfikacja na podstawie 4 zdjęć", mock_res.photo_evidence)


class TestChallengerExtremeListingInputs(unittest.TestCase):
    """Stress-test analyzer with boundary, pathological, and extreme listing parameters."""

    def setUp(self):
        self.analyzer = MockAIAnalyzer()

    def test_zero_area_sqm_rejection_in_model(self):
        """RentalListing model strictly rejects area_sqm <= 0."""
        from pydantic import ValidationError

        with self.assertRaises(ValidationError):
            RentalListing(
                id="zero_area",
                source="sample",
                country="Poland",
                city="Warsaw",
                title="Zero area",
                url="https://example.com/zero",
                price_pln=3000.0,
                area_sqm=0.0,
                rooms=1,
                latitude=52.2,
                longitude=21.0,
                description="Zero area flat",
            )

    def test_zero_area_sqm_mock_analyzer_tolerance(self):
        """MockAIAnalyzer tolerates an unvalidated/mock object with area_sqm=0 without ZeroDivisionError."""
        mock_listing = MagicMock()
        mock_listing.country = "Poland"
        mock_listing.city = "Warsaw"
        mock_listing.title = "Zero Area Mock"
        mock_listing.description = "Brak powierzchni"
        mock_listing.effective_price = 3000.0
        mock_listing.effective_admin_fee = 0.0
        mock_listing.area_sqm = 0.0
        mock_listing.rooms = 1
        mock_listing.currency = "PLN"
        mock_listing.photos = []
        mock_listing.admin_fee = None

        res = self.analyzer.analyze_listing(mock_listing)
        self.assertIsInstance(res, MultimodalAnalysis)
        self.assertGreater(res.admin_fee, 0.0)
        self.assertGreater(res.suitability_score, 0)
        self.assertLessEqual(res.suitability_score, 100)

    def test_empty_description_and_empty_title(self):
        """Empty description and whitespace title produce valid MultimodalAnalysis with sensible defaults."""
        listing = RentalListing(
            id="empty_desc_01",
            source="sample",
            country="Poland",
            city="Warsaw",
            title="Minimal",
            url="https://example.com/empty",
            price_pln=2500.0,
            area_sqm=40.0,
            rooms=1,
            latitude=52.2,
            longitude=21.0,
            description="",
        )
        res = self.analyzer.analyze_listing(listing)

        self.assertEqual(res.base_rent, 2500.0)
        self.assertGreater(res.admin_fee, 0.0)
        self.assertGreater(res.estimated_utilities, 0.0)
        self.assertEqual(
            res.true_total_monthly_cost,
            round(2500.0 + res.admin_fee + res.estimated_utilities, 2),
        )
        self.assertEqual(res.pet_policy, PetPolicy.UNKNOWN.value)
        self.assertIn("Warsaw", res.summary)

    def test_massive_rent_10_million_pln(self):
        """Massive rent (10,000,000 PLN) handles financial math cleanly and clamps suitability score."""
        listing = RentalListing(
            id="huge_rent_01",
            source="sample",
            country="Poland",
            city="Warsaw",
            title="Luxury Castle",
            url="https://example.com/castle",
            price_pln=10_000_000.0,
            area_sqm=500.0,
            rooms=10,
            latitude=52.2,
            longitude=21.0,
            description="Luksusowy pałac, marmury, standard premium.",
        )
        res = self.analyzer.analyze_listing(listing)

        self.assertEqual(res.base_rent, 10_000_000.0)
        self.assertEqual(
            res.true_total_monthly_cost,
            round(10_000_000.0 + res.admin_fee + res.estimated_utilities, 2),
        )
        self.assertGreaterEqual(res.suitability_score, 0)
        self.assertLessEqual(res.suitability_score, 100)

    def test_zero_admin_fee_and_explicit_no_fee(self):
        """Admin fee of 0.0 retains 0.0 and reconciles total cost."""
        listing = RentalListing(
            id="zero_admin_01",
            source="sample",
            country="Poland",
            city="Warsaw",
            title="Bez czynszu administracyjnego",
            url="https://example.com/no_fee",
            price_pln=3200.0,
            admin_fee=0.0,
            area_sqm=42.0,
            rooms=2,
            latitude=52.2,
            longitude=21.0,
            description="Czynsz w cenie najmu, brak dodatkowego czynszu.",
        )
        res = self.analyzer.analyze_listing(listing)
        self.assertEqual(
            res.true_total_monthly_cost,
            round(3200.0 + res.admin_fee + res.estimated_utilities, 2),
        )

    def test_negative_values_defensive_clamping(self):
        """Mock listing with negative price clamps base_rent to 0.0."""
        mock_listing = MagicMock()
        mock_listing.country = "Poland"
        mock_listing.city = "Warsaw"
        mock_listing.title = "Negative Rent Mock"
        mock_listing.description = "Opis"
        mock_listing.effective_price = -500.0
        mock_listing.effective_admin_fee = 0.0
        mock_listing.area_sqm = 40.0
        mock_listing.rooms = 1
        mock_listing.currency = "PLN"
        mock_listing.photos = []
        mock_listing.admin_fee = None

        res = self.analyzer.analyze_listing(mock_listing)
        self.assertEqual(res.base_rent, 0.0)
        self.assertGreaterEqual(res.true_total_monthly_cost, 0.0)

    def test_mixed_multilingual_text_poland_with_italian_terms(self):
        """Polish listing with Italian terms is processed cleanly without crashing."""
        listing = RentalListing(
            id="pl_with_it",
            source="sample",
            country="Poland",
            city="Warsaw",
            title="Appartamento moderno a Varsavia",
            url="https://example.com/bilingual_pl",
            price_pln=4000.0,
            area_sqm=55.0,
            rooms=2,
            latitude=52.23,
            longitude=21.01,
            description="Appartamento recente, spese condominiali 150 euro, cauzione 3 mensilita, animali non ammessi.",
        )
        res = self.analyzer.analyze_listing(listing)

        self.assertEqual(res.base_rent, 4000.0)
        self.assertEqual(res.cost_breakdown.currency, "PLN")
        self.assertIsInstance(res.suitability_score, int)
        self.assertGreaterEqual(res.suitability_score, 0)
        self.assertLessEqual(res.suitability_score, 100)

    def test_mixed_multilingual_text_italy_with_polish_terms(self):
        """Italian listing with Polish terms is processed cleanly without crashing."""
        listing = RentalListing(
            id="it_with_pl",
            source="sample",
            country="Italy",
            city="Venezia",
            title="Mieszkanie w Wenecji",
            url="https://example.com/bilingual_it",
            price_eur=950.0,
            area_sqm=50.0,
            rooms=2,
            latitude=45.44,
            longitude=12.33,
            description="Czynsz administracyjny 300 zł, kaucja zwrotna 2000 zł, najem okazjonalny, zakaz zwierząt.",
        )
        res = self.analyzer.analyze_listing(listing)

        self.assertEqual(res.base_rent, 950.0)
        self.assertEqual(res.cost_breakdown.currency, "EUR")
        self.assertIsInstance(res.suitability_score, int)
        self.assertGreaterEqual(res.suitability_score, 0)
        self.assertLessEqual(res.suitability_score, 100)

    def test_pathological_massive_text_100k_characters(self):
        """100,000-character description does not trigger ReDoS and evaluates within 0.5s."""
        repeated_chunk = "Czynsz administracyjny 500 zł, media 150 zł, kaucja 3000 zł. " * 1500
        listing = RentalListing(
            id="massive_text_01",
            source="sample",
            country="Poland",
            city="Warsaw",
            title="Mieszkanie z długim opisem",
            url="https://example.com/huge_text",
            price_pln=3000.0,
            area_sqm=50.0,
            rooms=2,
            latitude=52.2,
            longitude=21.0,
            description=repeated_chunk,
        )

        t0 = time.time()
        res = self.analyzer.analyze_listing(listing)
        elapsed = time.time() - t0

        self.assertLess(elapsed, 0.5, f"ReDoS suspected: {elapsed:.3f}s")
        self.assertEqual(res.admin_fee, 500.0)
        self.assertEqual(res.estimated_utilities, 150.0)

    def test_red_flags_stacking_suitability_score_floor(self):
        """Severe red flags stack and lower score, but result is strictly clamped to >= 0."""
        text_hostile = (
            "Wymóg najmu okazjonalnego ze wskazaniem innego lokalu. "
            "Ubezpieczenie OC najemcy obowiązkowe. "
            "Kaucja 15000 zł. "
            "Zakaz trzymania zwierząt. Zakaz palenia. "
            "Nie dla studentów, tylko osoby pracujące. "
            "Do generalnego remontu, meblościanka PRL."
        )
        listing = RentalListing(
            id="hostile_listing",
            source="sample",
            country="Poland",
            city="Warsaw",
            title="Niekorzystna oferta",
            url="https://example.com/hostile",
            price_pln=5000.0,
            area_sqm=20.0,  # 250 PLN/sqm -> severe penalty
            rooms=1,
            latitude=52.2,
            longitude=21.0,
            description=text_hostile,
        )
        res = self.analyzer.analyze_listing(listing)

        self.assertGreaterEqual(len(res.red_flags), 4)
        self.assertGreaterEqual(res.suitability_score, 0)
        self.assertLessEqual(res.suitability_score, 40)

    def test_perfect_listing_suitability_score_ceiling(self):
        """Flawless luxury listing with exceptional value clamps strictly to <= 100."""
        text_perfect = (
            "Luksusowy penthouse, standard premium, marmury, dębowy parkiet, ochrona 24/7. "
            "Zwierzęta są akceptowane i mile widziane. "
            "Czynsz administracyjny: 500 zł. Media: 150 zł. Kaucja: 3000 zł. "
            "Brak jakichkolwiek ograniczeń."
        )
        listing = RentalListing(
            id="perfect_listing",
            source="sample",
            country="Poland",
            city="Warsaw",
            title="Idealny apartament",
            url="https://example.com/perfect",
            price_pln=3000.0,
            area_sqm=100.0,  # 30 PLN/sqm -> massive value bonus
            rooms=4,
            latitude=52.2,
            longitude=21.0,
            description=text_perfect,
        )
        res = self.analyzer.analyze_listing(listing)

        self.assertEqual(res.renovation_grade, RenovationGrade.LUXURY.value)
        self.assertEqual(res.pet_policy, PetPolicy.ALLOWED.value)
        self.assertLessEqual(res.suitability_score, 100)
        self.assertGreaterEqual(res.suitability_score, 85)


class TestChallengerLiveFallback(unittest.TestCase):
    """Stress-test AIAnalyzer automated fallback mechanism on API failures."""

    def setUp(self):
        self.sample_listing = RentalListing(
            id="fb_01",
            source="sample",
            country="Poland",
            city="Warsaw",
            title="Kawalerka Śródmieście",
            url="https://example.com/fb_01",
            price_pln=3200.0,
            area_sqm=35.0,
            rooms=1,
            latitude=52.23,
            longitude=21.01,
            description="Kawalerka po remoncie, czynsz administracyjny: 500 zł, media: 120 zł, zwierzęta akceptowane.",
        )

    def test_live_gemini_429_quota_exhaustion_fallback(self):
        """When live Gemini client raises HTTP 429 quota exhaustion, facade falls back to MockAIAnalyzer."""
        analyzer = AIAnalyzer(mock=False, api_key="AIzaSyValidDummy12345", fallback_on_error=True)
        mock_client = MagicMock()
        mock_client.analyze_listing.side_effect = RuntimeError("Error 429: Resource has been exhausted (quota exceeded)")
        analyzer._gemini_client = mock_client
        analyzer._mode = "gemini"

        with self.assertLogs("rentsearch.ai.analyzer", level="WARNING") as cm:
            res = analyzer.analyze_listing(self.sample_listing)

        self.assertIsInstance(res, MultimodalAnalysis)
        self.assertEqual(res.base_rent, 3200.0)
        self.assertEqual(res.admin_fee, 500.0)
        self.assertEqual(res.pet_policy, PetPolicy.ALLOWED.value)
        self.assertTrue(any("429" in log for log in cm.output))

    def test_live_gemini_503_service_unavailable_fallback(self):
        """When live Gemini client raises HTTP 503 Service Unavailable, facade falls back gracefully."""
        analyzer = AIAnalyzer(mock=False, api_key="AIzaSyValidDummy12345", fallback_on_error=True)
        mock_client = MagicMock()
        mock_client.analyze_listing.side_effect = RuntimeError("503 ServerError: The model is currently experiencing high demand.")
        analyzer._gemini_client = mock_client
        analyzer._mode = "gemini"

        with self.assertLogs("rentsearch.ai.analyzer", level="WARNING") as cm:
            res = analyzer.analyze_listing(self.sample_listing)

        self.assertIsInstance(res, MultimodalAnalysis)
        self.assertTrue(any("503" in log for log in cm.output))

    def test_live_gemini_network_timeout_fallback(self):
        """When live Gemini client raises network timeout, facade falls back to mock."""
        analyzer = AIAnalyzer(mock=False, api_key="AIzaSyValidDummy12345", fallback_on_error=True)
        mock_client = MagicMock()
        mock_client.analyze_listing.side_effect = requests.exceptions.Timeout("HTTPSConnectionPool: Read timed out.")
        analyzer._gemini_client = mock_client
        analyzer._mode = "gemini"

        res = analyzer.analyze_listing(self.sample_listing)
        self.assertIsInstance(res, MultimodalAnalysis)
        self.assertEqual(res.base_rent, 3200.0)

    def test_live_gemini_corrupted_response_fallback(self):
        """When live Gemini response cannot be parsed or decoded, facade falls back to mock."""
        analyzer = AIAnalyzer(mock=False, api_key="AIzaSyValidDummy12345", fallback_on_error=True)
        mock_client = MagicMock()
        mock_client.analyze_listing.side_effect = ValueError("Failed to decode JSON from Gemini response")
        analyzer._gemini_client = mock_client
        analyzer._mode = "gemini"

        res = analyzer.analyze_listing(self.sample_listing)
        self.assertIsInstance(res, MultimodalAnalysis)
        self.assertEqual(res.true_total_monthly_cost, round(3200.0 + res.admin_fee + res.estimated_utilities, 2))

    def test_fallback_disabled_raises_live_exception(self):
        """When fallback_on_error=False, runtime exception is raised to caller."""
        analyzer = AIAnalyzer(mock=False, api_key="AIzaSyValidDummy12345", fallback_on_error=False)
        mock_client = MagicMock()
        mock_client.analyze_listing.side_effect = RuntimeError("Fatal unhandled API crash")
        analyzer._gemini_client = mock_client
        analyzer._mode = "gemini"

        with self.assertRaises(RuntimeError):
            analyzer.analyze_listing(self.sample_listing)

    def test_batch_resilience_partial_failure(self):
        """Batch of 5 listings where 2 raise live API exceptions completes all 5 via fallback."""
        analyzer = AIAnalyzer(mock=False, api_key="AIzaSyValidDummy12345", fallback_on_error=True)
        mock_client = MagicMock()

        call_count = [0]
        def side_effect(listing):
            call_count[0] += 1
            if call_count[0] in (2, 4):
                raise RuntimeError(f"Error 429 on listing call {call_count[0]}")
            return MockAIAnalyzer().analyze_listing(listing)

        mock_client.analyze_listing.side_effect = side_effect
        analyzer._gemini_client = mock_client
        analyzer._mode = "gemini"

        listings = [self.sample_listing] * 5
        results = analyzer.analyze_batch(listings)

        self.assertEqual(len(results), 5)
        for r in results:
            self.assertIsInstance(r, MultimodalAnalysis)
            self.assertEqual(r.base_rent, 3200.0)


class TestChallengerParserSanitization(unittest.TestCase):
    """Stress-test Gemini response parser against conversational text, math discrepancies, and invalid enums."""

    def setUp(self):
        self.listing = RentalListing(
            id="parser_01",
            source="sample",
            country="Poland",
            city="Warsaw",
            title="Apartament",
            url="https://example.com/p1",
            price_pln=3000.0,
            area_sqm=50.0,
            rooms=2,
            latitude=52.2,
            longitude=21.0,
            description="Opis",
        )

    def test_conversational_text_wrapping_fenced_json(self):
        """LLM wrapping JSON with conversational greetings and closing text parses cleanly."""
        raw_llm = """
        Hello! Here is the full rental analysis you requested:
        ```json
        {
            "base_rent": 3000.0,
            "admin_fee": 600.0,
            "estimated_utilities": 150.0,
            "true_total_monthly_cost": 3750.0,
            "renovation_grade": "Modern",
            "pet_policy": "Allowed",
            "lease_terms": "Min. 12 months",
            "red_flags": [],
            "suitability_score": 85,
            "summary": "Great modern apartment in Warsaw."
        }
        ```
        Let me know if you need any additional insights!
        """
        analysis = parse_gemini_analysis_response(raw_llm, self.listing)
        self.assertEqual(analysis.base_rent, 3000.0)
        self.assertEqual(analysis.admin_fee, 600.0)
        self.assertEqual(analysis.true_total_monthly_cost, 3750.0)

    def test_arithmetic_reconciliation_overrides_llm_math_error(self):
        """LLM hallucinating true_total_monthly_cost is strictly overwritten by sum of parts."""
        raw_dict = {
            "base_rent": 4000.0,
            "admin_fee": 800.0,
            "estimated_utilities": 250.0,
            "true_total_monthly_cost": 9999.0,  # Deliberate hallucinated sum
            "renovation_grade": "Good",
            "pet_policy": "Allowed",
            "lease_terms": "1 year",
            "red_flags": [],
            "suitability_score": 75,
            "summary": "Summary",
        }
        analysis = parse_gemini_analysis_response(raw_dict, self.listing)
        self.assertEqual(analysis.true_total_monthly_cost, 5050.0)
        self.assertEqual(analysis.cost_breakdown.true_total_monthly_cost, 5050.0)

    def test_suitability_score_clamping_above_100_and_below_0(self):
        """Suitability scores outside [0, 100] are clamped."""
        # Score > 100
        raw_over = {"base_rent": 3000.0, "suitability_score": 150}
        analysis_over = parse_gemini_analysis_response(raw_over, self.listing)
        self.assertEqual(analysis_over.suitability_score, 100)

        # Score < 0
        raw_under = {"base_rent": 3000.0, "suitability_score": -25}
        analysis_under = parse_gemini_analysis_response(raw_under, self.listing)
        self.assertEqual(analysis_under.suitability_score, 0)

    def test_enum_case_insensitivity_and_synonyms(self):
        """Lower-case, hyphenated, or synonym enums map cleanly to valid enum values."""
        mappings = [
            ("luxury", RenovationGrade.LUXURY.value),
            ("high", RenovationGrade.LUXURY.value),
            ("modern", RenovationGrade.MODERN.value),
            ("needs renovation", RenovationGrade.NEEDS_RENOVATION.value),
            ("needs_renovation", RenovationGrade.NEEDS_RENOVATION.value),
            ("dated", RenovationGrade.DATED.value),
            ("low", RenovationGrade.DATED.value),
        ]
        for input_val, expected_val in mappings:
            raw = {"base_rent": 3000.0, "renovation_grade": input_val}
            parsed = parse_gemini_analysis_response(raw, self.listing)
            self.assertEqual(parsed.renovation_grade, expected_val)


if __name__ == "__main__":
    unittest.main()
