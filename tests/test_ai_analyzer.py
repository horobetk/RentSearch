"""
Comprehensive unit tests for RentSearch AI Multimodal Analysis:
- Deterministic MockAIAnalyzer on Warsaw & Venezia datasets
- ImageHandler retrieval, normalization, caching, and downscaling
- Gemini prompt builder & JSON response normalization parser
- Unified AIAnalyzer facade routing and fallback behavior
100% hermetic (zero external network I/O).
"""

import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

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
    MultimodalAnalysis,
    PetPolicy,
    RentalListing,
    RenovationGrade,
)


class TestMockAIAnalyzer(unittest.TestCase):
    """Hermetic tests for MockAIAnalyzer on Polish and Italian sample listings."""

    def setUp(self):
        self.analyzer = MockAIAnalyzer()
        self.wa_path = Path("data/sample_listings_warsaw.json")
        self.ve_path = Path("data/sample_listings_venezia.json")

        self.wa_listings = [
            RentalListing.model_validate(x)
            for x in json.loads(self.wa_path.read_text(encoding="utf-8"))
        ]
        self.ve_listings = [
            RentalListing.model_validate(x)
            for x in json.loads(self.ve_path.read_text(encoding="utf-8"))
        ]

    def test_sample_warsaw_01(self):
        """Warsaw Sample 1: 3800 + 750 + 120 = 4670 PLN, Pets Allowed, Modern."""
        listing = self.wa_listings[0]
        res = self.analyzer.analyze_listing(listing)

        self.assertEqual(res.base_rent, 3800.0)
        self.assertEqual(res.admin_fee, 750.0)
        self.assertEqual(res.estimated_utilities, 120.0)
        self.assertEqual(res.true_total_monthly_cost, 4670.0)
        self.assertEqual(res.pet_policy, PetPolicy.ALLOWED.value)
        self.assertEqual(res.renovation_grade, RenovationGrade.MODERN.value)
        self.assertGreaterEqual(res.suitability_score, 70)
        self.assertIn("Warsaw", res.summary)
        self.assertIsNotNone(res.cost_breakdown)
        self.assertEqual(res.cost_breakdown.deposit, 4500.0)

    def test_sample_warsaw_02_red_flags(self):
        """Warsaw Sample 2: Najem okazjonalny and strict pet ban red flags."""
        listing = self.wa_listings[1]
        res = self.analyzer.analyze_listing(listing)

        self.assertEqual(res.base_rent, 4500.0)
        self.assertEqual(res.admin_fee, 920.0)
        self.assertEqual(res.estimated_utilities, 180.0)
        self.assertEqual(res.true_total_monthly_cost, 5600.0)
        self.assertEqual(res.pet_policy, PetPolicy.FORBIDDEN.value)
        # Red flag contains najem okazjonalny
        has_okazjonalny = any("najmu okazjonalnego" in f.lower() for f in res.red_flags)
        self.assertTrue(has_okazjonalny, f"Expected najem okazjonalny in {res.red_flags}")
        has_pet_ban = any("zwierząt" in f.lower() for f in res.red_flags)
        self.assertTrue(has_pet_ban, f"Expected pet ban in {res.red_flags}")
        self.assertEqual(res.cost_breakdown.deposit, 5500.0)

    def test_sample_warsaw_03_luxury(self):
        """Warsaw Sample 3: Luxury finish, tenant OC insurance red flag, pets negotiable."""
        listing = self.wa_listings[2]
        res = self.analyzer.analyze_listing(listing)

        self.assertEqual(res.base_rent, 5200.0)
        self.assertEqual(res.admin_fee, 1050.0)
        self.assertEqual(res.estimated_utilities, 150.0)
        self.assertEqual(res.true_total_monthly_cost, 6400.0)
        self.assertEqual(res.pet_policy, PetPolicy.NEGOTIABLE.value)
        self.assertEqual(res.renovation_grade, RenovationGrade.LUXURY.value)
        has_oc = any("oc najemcy" in f.lower() for f in res.red_flags)
        self.assertTrue(has_oc, f"Expected OC insurance red flag in {res.red_flags}")

    def test_sample_venezia_01(self):
        """Venezia Sample 1: 850 + 120 + 80 = 1050 EUR, Pets Allowed, Modern."""
        listing = self.ve_listings[0]
        res = self.analyzer.analyze_listing(listing)

        self.assertEqual(res.base_rent, 850.0)
        self.assertEqual(res.admin_fee, 120.0)
        self.assertEqual(res.estimated_utilities, 80.0)
        self.assertEqual(res.true_total_monthly_cost, 1050.0)
        self.assertEqual(res.pet_policy, PetPolicy.ALLOWED.value)
        self.assertEqual(res.renovation_grade, RenovationGrade.MODERN.value)
        self.assertEqual(res.cost_breakdown.deposit, 1700.0)

    def test_sample_venezia_02_guarantor(self):
        """Venezia Sample 2: Transitory contract/guarantor, 3 months deposit, pet ban."""
        listing = self.ve_listings[1]
        res = self.analyzer.analyze_listing(listing)

        self.assertEqual(res.base_rent, 720.0)
        self.assertEqual(res.admin_fee, 140.0)
        self.assertEqual(res.estimated_utilities, 70.0)
        self.assertEqual(res.true_total_monthly_cost, 930.0)
        self.assertEqual(res.pet_policy, PetPolicy.FORBIDDEN.value)
        has_transitorio = any("transitorio" in f.lower() or "garante" in f.lower() for f in res.red_flags)
        self.assertTrue(has_transitorio, f"Expected transitorio/garante in {res.red_flags}")
        self.assertEqual(res.cost_breakdown.deposit, 2160.0)

    def test_sample_venezia_03_historic(self):
        """Venezia Sample 3: Canal view, travi a vista -> Luxury/character, pets negotiable."""
        listing = self.ve_listings[2]
        res = self.analyzer.analyze_listing(listing)

        self.assertEqual(res.base_rent, 1400.0)
        self.assertEqual(res.admin_fee, 60.0)
        self.assertEqual(res.estimated_utilities, 110.0)
        self.assertEqual(res.true_total_monthly_cost, 1570.0)
        self.assertEqual(res.pet_policy, PetPolicy.NEGOTIABLE.value)
        self.assertEqual(res.renovation_grade, RenovationGrade.LUXURY.value)

    def test_empty_description_graceful(self):
        """Listing with empty title and description does not crash and produces valid MultimodalAnalysis."""
        empty_listing = RentalListing(
            id="empty_01",
            source="test",
            country="Poland",
            city="Warsaw",
            title="Apartment",
            url="https://rentsearch.local/listings/empty_01",
            price_pln=3000.0,
            area_sqm=50.0,
            rooms=2,
            latitude=52.2,
            longitude=21.0,
            description="",
            photos=[],
        )
        res = self.analyzer.analyze_listing(empty_listing)

        self.assertEqual(res.base_rent, 3000.0)
        self.assertGreater(res.admin_fee, 0.0)
        self.assertGreater(res.estimated_utilities, 0.0)
        self.assertAlmostEqual(res.true_total_monthly_cost, 3000.0 + res.admin_fee + res.estimated_utilities, places=2)
        self.assertIn(res.renovation_grade, [g.value for g in RenovationGrade])
        self.assertEqual(res.pet_policy, PetPolicy.UNKNOWN.value)
        self.assertGreaterEqual(res.suitability_score, 0)
        self.assertLessEqual(res.suitability_score, 100)

    def test_determinism_50_iterations(self):
        """50 sequential executions on identical listing produce 100% strictly identical outputs."""
        listing = self.wa_listings[0]
        first_dict = self.analyzer.analyze_listing(listing).model_dump()

        for _ in range(50):
            current_dict = self.analyzer.analyze_listing(listing).model_dump()
            self.assertEqual(first_dict, current_dict)


class TestImageHandler(unittest.TestCase):
    """Hermetic tests for ImageHandler caching, conversion, and error handling."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.handler = ImageHandler(cache_dir=self.temp_dir.name, max_images=4)

    def tearDown(self):
        self.temp_dir.cleanup()

    def _create_sample_jpeg_bytes(self, width: int = 100, height: int = 100) -> bytes:
        img = Image.new("RGB", (width, height), color=(200, 100, 50))
        buf = io.BytesIO()
        img.save(buf, format="JPEG")
        return buf.getvalue()

    def test_local_image_loading(self):
        """Valid local image file is read, normalized, and cached."""
        test_file = Path(self.temp_dir.name) / "test_img.jpg"
        test_file.write_bytes(self._create_sample_jpeg_bytes(200, 150))

        result = self.handler.get_image(str(test_file))
        self.assertIsNotNone(result)
        data, mime = result
        self.assertEqual(mime, "image/jpeg")
        self.assertGreater(len(data), 0)

    def test_missing_local_file(self):
        """Non-existent file path returns None gracefully."""
        result = self.handler.get_image("data/non_existent_photo_99999.jpg")
        self.assertIsNone(result)

    @patch("src.ai.image_handler.requests.get")
    def test_remote_download_mocked_200(self, mock_get):
        """Remote image returns 200, is normalized, cached in-memory and on-disk."""
        sample_bytes = self._create_sample_jpeg_bytes(300, 200)
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.content = sample_bytes
        mock_get.return_value = mock_resp

        uri = "https://example.com/photos/listing1.jpg"
        result = self.handler.get_image(uri)

        self.assertIsNotNone(result)
        mock_get.assert_called_once()
        # Second call should hit memory cache without re-requesting
        mock_get.reset_mock()
        cached_result = self.handler.get_image(uri)
        self.assertEqual(result, cached_result)
        mock_get.assert_not_called()

    @patch("src.ai.image_handler.requests.get")
    def test_remote_download_mocked_404(self, mock_get):
        """HTTP 404 returns None without raising an exception."""
        mock_resp = MagicMock()
        mock_resp.status_code = 404
        mock_get.return_value = mock_resp

        result = self.handler.get_image("https://example.com/missing.jpg")
        self.assertIsNone(result)

    @patch("src.ai.image_handler.requests.get")
    def test_remote_download_timeout(self, mock_get):
        """Network timeout returns None without raising an exception."""
        import requests
        mock_get.side_effect = requests.exceptions.Timeout("Connection timed out")

        result = self.handler.get_image("https://example.com/slow.jpg")
        self.assertIsNone(result)

    def test_image_resize_downscales_large_images(self):
        """Images larger than 1280px are downscaled preserving aspect ratio."""
        large_bytes = self._create_sample_jpeg_bytes(width=2000, height=1000)
        test_file = Path(self.temp_dir.name) / "large.jpg"
        test_file.write_bytes(large_bytes)

        result = self.handler.get_image(str(test_file))
        self.assertIsNotNone(result)
        data, _ = result

        with Image.open(io.BytesIO(data)) as img:
            w, h = img.size
            self.assertLessEqual(max(w, h), 1280)
            self.assertEqual(w, 1280)
            self.assertEqual(h, 640)

    def test_max_images_limit(self):
        """process_photos honors max_images threshold."""
        paths = [f"file_{i}.jpg" for i in range(10)]
        with patch.object(self.handler, "get_image", return_value=(b"fake_jpg", "image/jpeg")) as mock_get:
            res = self.handler.process_photos(paths)
            self.assertEqual(len(res), 4)
            self.assertEqual(mock_get.call_count, 4)

    def test_clear_cache(self):
        """clear_cache removes files and memory entries."""
        sample_bytes = self._create_sample_jpeg_bytes(100, 100)
        test_file = Path(self.temp_dir.name) / "to_cache.jpg"
        test_file.write_bytes(sample_bytes)

        self.handler.get_image(str(test_file))
        self.assertGreater(len(self.handler._memory_cache), 0)

        self.handler.clear_cache()
        self.assertEqual(len(self.handler._memory_cache), 0)


class TestGeminiAnalyzerAndParser(unittest.TestCase):
    """Hermetic tests for Gemini prompt builder and response parser."""

    def setUp(self):
        self.listing = RentalListing(
            id="wa_test_01",
            source="test",
            country="Poland",
            city="Warsaw",
            title="Nowoczesne mieszkanie",
            url="https://rentsearch.local/listings/wa_test_01",
            price_pln=3500.0,
            admin_fee=600.0,
            area_sqm=45.0,
            rooms=2,
            latitude=52.23,
            longitude=21.01,
            description="Lokal po remoncie. Kaucja 4000 zł.",
            photos=["https://img.local/1.jpg"],
        )

    def test_build_listing_prompt(self):
        """Prompt builder includes title, metadata, currency, and description."""
        prompt = build_listing_prompt(self.listing)
        self.assertIn("Poland", prompt)
        self.assertIn("Warsaw", prompt)
        self.assertIn("3500.0 PLN", prompt)
        self.assertIn("600.0 PLN", prompt)
        self.assertIn("45.0 m²", prompt)
        self.assertIn("Nowoczesne mieszkanie", prompt)

    def test_parse_gemini_analysis_response_markdown_fence(self):
        """Markdown code fenced JSON is cleanly extracted and validated."""
        raw_json_str = """
        ```json
        {
            "base_rent": 3500.0,
            "admin_fee": 600.0,
            "estimated_utilities": 150.0,
            "true_total_monthly_cost": 4250.0,
            "renovation_grade": "Modern",
            "pet_policy": "Allowed",
            "lease_terms": "Min. 12 months",
            "red_flags": [],
            "suitability_score": 85,
            "summary": "Great modern apartment in Warsaw.",
            "photo_evidence": "Confirmed modern finishes."
        }
        ```
        """
        analysis = parse_gemini_analysis_response(raw_json_str, self.listing)
        self.assertEqual(analysis.base_rent, 3500.0)
        self.assertEqual(analysis.admin_fee, 600.0)
        self.assertEqual(analysis.estimated_utilities, 150.0)
        self.assertEqual(analysis.true_total_monthly_cost, 4250.0)
        self.assertEqual(analysis.renovation_grade, RenovationGrade.MODERN.value)
        self.assertEqual(analysis.pet_policy, PetPolicy.ALLOWED.value)
        self.assertEqual(analysis.suitability_score, 85)

    def test_parse_gemini_analysis_response_casing_and_enums(self):
        """Tolerates lowercase or synonym enums ("luxury" -> Luxury, "yes" -> Allowed)."""
        raw_dict = {
            "base_rent": 3500.0,
            "admin_fee": 600.0,
            "estimated_utilities": 100.0,
            "true_total_monthly_cost": 4200.0,
            "renovation_grade": "luxury",
            "pet_policy": "yes",
            "lease_terms": "Standard",
            "red_flags": "Mandatory tenant insurance",
            "suitability_score": 90,
            "summary": "Summary text",
        }
        analysis = parse_gemini_analysis_response(raw_dict, self.listing)
        self.assertEqual(analysis.renovation_grade, RenovationGrade.LUXURY.value)
        self.assertEqual(analysis.pet_policy, PetPolicy.ALLOWED.value)
        self.assertEqual(analysis.red_flags, ["Mandatory tenant insurance"])

    def test_parse_gemini_analysis_response_math_reconciliation(self):
        """Reconciles true_total_monthly_cost if Gemini made an arithmetic error."""
        raw_dict = {
            "base_rent": 3000.0,
            "admin_fee": 500.0,
            "estimated_utilities": 200.0,
            "true_total_monthly_cost": 9999.0,  # Incorrect sum
            "renovation_grade": "Good",
            "pet_policy": "Forbidden",
            "lease_terms": "1 year",
            "red_flags": [],
            "suitability_score": 70,
            "summary": "Summary",
        }
        analysis = parse_gemini_analysis_response(raw_dict, self.listing)
        self.assertEqual(analysis.true_total_monthly_cost, 3700.0)

    def test_parse_gemini_analysis_response_invalid_json_raises(self):
        with self.assertRaises(ValueError):
            parse_gemini_analysis_response("THIS IS NOT JSON AT ALL", self.listing)


class TestAIAnalyzerFacade(unittest.TestCase):
    """Hermetic tests for the unified AIAnalyzer facade."""

    def setUp(self):
        self.sample_listing = RentalListing(
            id="wa_01",
            source="sample",
            country="Poland",
            city="Warsaw",
            title="Mieszkanie 2 pokoje",
            url="https://rentsearch.local/listings/wa_01",
            price_pln=3500.0,
            area_sqm=45.0,
            rooms=2,
            latitude=52.23,
            longitude=21.01,
            description="Opis lokalu",
            photos=[],
        )

    def test_explicit_mock_mode(self):
        analyzer = AIAnalyzer(mock=True)
        self.assertEqual(analyzer.mode, "mock")
        res = analyzer.analyze_listing(self.sample_listing)
        self.assertIsInstance(res, MultimodalAnalysis)

    def test_env_mock_mode(self):
        with patch.dict(os.environ, {"MOCK_AI": "true"}):
            analyzer = AIAnalyzer()
            self.assertEqual(analyzer.mode, "mock")

    def test_placeholder_key_defaults_to_mock(self):
        analyzer = AIAnalyzer(api_key="your_gemini_api_key_here")
        self.assertEqual(analyzer.mode, "mock")

    def test_live_api_failure_fallback_to_mock(self):
        """When live Gemini client raises an exception, facade falls back to MockAIAnalyzer."""
        analyzer = AIAnalyzer(mock=False, api_key="AIzaSyValidDummyKey12345678", fallback_on_error=True)
        # Mock the live client to raise rate limit exception
        mock_gemini = MagicMock()
        mock_gemini.analyze_listing.side_effect = RuntimeError("Rate limit 429: Quota exceeded")
        analyzer._gemini_client = mock_gemini
        analyzer._mode = "gemini"

        # Calling analyze_listing should not raise; should return fallback analysis
        res = analyzer.analyze_listing(self.sample_listing)
        self.assertIsInstance(res, MultimodalAnalysis)
        self.assertEqual(res.base_rent, 3500.0)

    def test_live_api_failure_raises_when_fallback_disabled(self):
        analyzer = AIAnalyzer(mock=False, api_key="AIzaSyValidDummyKey12345678", fallback_on_error=False)
        mock_gemini = MagicMock()
        mock_gemini.analyze_listing.side_effect = RuntimeError("Fatal API error")
        analyzer._gemini_client = mock_gemini
        analyzer._mode = "gemini"

        with self.assertRaises(RuntimeError):
            analyzer.analyze_listing(self.sample_listing)

    def test_batch_processing(self):
        analyzer = AIAnalyzer(mock=True)
        listings = [self.sample_listing, self.sample_listing]
        results = analyzer.analyze_batch(listings)
        self.assertEqual(len(results), 2)
        self.assertIsInstance(results[0], MultimodalAnalysis)
        self.assertIsInstance(results[1], MultimodalAnalysis)


if __name__ == "__main__":
    unittest.main()
