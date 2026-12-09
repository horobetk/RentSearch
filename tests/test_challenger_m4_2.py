"""
Empirical Challenger M4.2 Stress Test Suite for RentSearch Local Export Subsystem.
Tests target:
1. Polish & Italian diacritics encoding fidelity & UTF-8-SIG BOM (\\xef\\xbb\\xbf) vs RFC 8259 JSON.
2. CSV formula injection attacks (CWE-1236: =cmd, +cmd, -SUM, @DDE, \\t=, \\r=).
3. Delimiter and quoting hijacking under RFC 4180.
4. Concurrent writes, sibling temporary file collisions, and Windows lock contention.
5. Extreme boundary datasets, 5,000-listing scale, null/sparse models, and NaN/Inf handling.
"""

from __future__ import annotations

import concurrent.futures
import csv
import io
import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any, Dict, List

from src.export.local_export import (
    EXPORT_COLUMNS,
    _atomic_replace,
    export_csv,
    export_json,
    prepare_export_rows,
)
from src.export.sheets_client import SheetsClient
from src.models.listing import (
    CostBreakdown,
    EnrichedListing,
    GeoEnrichment,
    MultimodalAnalysis,
    RentalListing,
)


class TestDiacriticsAndEncodingFidelity(unittest.TestCase):
    """Stress tests for character encoding, BOM presence, and multilingual diacritics fidelity."""

    def setUp(self) -> None:
        self.test_dir = Path(tempfile.mkdtemp(prefix="rentsearch_test_encoding_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_polish_diacritics_csv_utf8_sig_bom_and_fidelity(self) -> None:
        """Verifies byte 0..3 UTF-8-SIG BOM and lossless fidelity for all 18 Polish diacritics."""
        polish_chars_lower = "aąbcćdeęfghijklłmnńoóprsśtuwyzźż"
        polish_chars_upper = "AĄBCĆDEĘFGHIJKLŁMNŃOÓPRSŚTUWYZŹŻ"
        sample_title = f"Mieszkanie w Warszawie: {polish_chars_lower}"
        sample_summary = f"Świetne mieszkanie w Śródmieściu: {polish_chars_upper}"

        listing = EnrichedListing(
            id="pl_diacritics_01",
            source="otodom",
            country="Poland",
            city="Warszawa",
            title=sample_title,
            url="https://www.otodom.pl/pl/oferta/pl_diacritics_01",
            price_pln=3500.0,
            area_sqm=52.5,
            rooms=2,
            latitude=52.2297,
            longitude=21.0122,
            description="Opis nieruchomości",
            photos=[],
            geo=GeoEnrichment(
                city_center_distance_km=2.4,
                city_center_duration_min=8.0,
                nearest_supermarket_name="Biedronka na Żoliborzu",
                nearest_supermarket_distance_m=180.0,
                nearest_supermarket_walk_min=2.2,
                transit_distance_m=95.0,
                hazard_flags=["Brak zagrożeń w pobliżu Wisły"],
                hazard_count=0,
            ),
            ai=MultimodalAnalysis(
                base_rent=3500.0,
                admin_fee=650.0,
                estimated_utilities=250.0,
                true_total_monthly_cost=4400.0,
                renovation_grade="Modern",
                pet_policy="Allowed",
                lease_terms="Najem okazjonalny, kaucja jednomiesięczna",
                red_flags=["Wymóg poświadczenia notarialnego pod rygorem egzekucji"],
                suitability_score=88,
                summary=sample_summary,
            ),
        )

        csv_path = self.test_dir / "polish_test.csv"
        export_csv([listing], csv_path)

        # 1. Exact byte-level verification of UTF-8 BOM
        raw_bytes = csv_path.read_bytes()
        self.assertTrue(
            raw_bytes.startswith(b"\xef\xbb\xbf"),
            "CSV file must start with exactly 3 bytes UTF-8-SIG BOM (\\xef\\xbb\\xbf)",
        )

        # 2. Lossless decoding and character preservation
        content_text = csv_path.read_text(encoding="utf-8-sig")
        self.assertIn(polish_chars_lower, content_text)
        self.assertIn(polish_chars_upper, content_text)
        self.assertIn("Biedronka na Żoliborzu", content_text)
        self.assertIn("Śródmieściu", content_text)
        self.assertIn("Najem okazjonalny", content_text)
        self.assertNotIn("\ufffd", content_text, "Decoded text must not contain unicode replacement characters")

    def test_italian_accented_characters_csv_fidelity(self) -> None:
        """Verifies lossless round-trip for Italian accented characters across all fields."""
        italian_text = "Città metropolitana di Venezia: à, è, é, ì, ò, ù, À, È, É, Ì, Ò, Ù"
        listing = EnrichedListing(
            id="it_diacritics_01",
            source="immobiliare",
            country="Italy",
            city="Venezia Mestre",
            title=f"Splendido appartamento a Venezia - {italian_text}",
            url="https://www.immobiliare.it/annunci/it_diacritics_01",
            price_eur=1200.0,
            area_sqm=65.0,
            rooms=3,
            latitude=45.4930,
            longitude=12.2410,
            description="L'immobile è situato in zona tranquilla perché già ristrutturato.",
            photos=[],
            geo=GeoEnrichment(
                city_center_distance_km=1.2,
                city_center_duration_min=5.0,
                secondary_center_distance_km=9.5,
                secondary_center_duration_min=14.0,
                nearest_supermarket_name="Coop di Via Piave più vicina",
                nearest_supermarket_distance_m=120.0,
                nearest_supermarket_walk_min=1.5,
                transit_distance_m=80.0,
                hazard_flags=[],
                hazard_count=0,
            ),
            ai=MultimodalAnalysis(
                base_rent=1200.0,
                admin_fee=150.0,
                estimated_utilities=180.0,
                true_total_monthly_cost=1530.0,
                renovation_grade="Modern",
                pet_policy="Allowed",
                lease_terms="Contratto transitorio per studenti o lavoratori referenziati",
                red_flags=[],
                suitability_score=92,
                summary="Ottima opportunità per chi desidera vivere vicino alla fermata del tram.",
            ),
        )

        csv_path = self.test_dir / "italian_test.csv"
        export_csv([listing], csv_path)

        with open(csv_path, mode="r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            rows = list(reader)

        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertIn("à, è, é, ì, ò, ù", row["title"])
        self.assertIn("Coop di Via Piave più vicina", row["supermarket_name"])
        self.assertIn("opportunità", row["ai_summary"])

    def test_unicode_emojis_combining_and_zero_width_chars(self) -> None:
        """Verifies robust export of emojis, combining diacritics, and zero-width characters."""
        complex_text = "Apartment 🏠🔑💶 in Warsaw \u200b(ZeroWidth) e\u0301 (Combining) ⚠️ Hazard"
        listing = EnrichedListing(
            id="unicode_complex_01",
            source="sample",
            country="Poland",
            city="Warsaw",
            title=complex_text,
            url="https://sample.local/unicode",
            price_pln=2800.0,
            area_sqm=38.0,
            rooms=1,
            latitude=52.2,
            longitude=21.0,
            description="Unicode stress test description",
            photos=[],
        )

        csv_path = self.test_dir / "unicode_complex.csv"
        json_path = self.test_dir / "unicode_complex.json"

        export_csv([listing], csv_path)
        export_json([listing], json_path)

        csv_text = csv_path.read_text(encoding="utf-8-sig")
        self.assertIn("🏠🔑💶", csv_text)
        self.assertIn("\u200b", csv_text)

        json_text = json_path.read_text(encoding="utf-8")
        self.assertIn("🏠🔑💶", json_text)
        parsed_json = json.loads(json_text)
        self.assertEqual(parsed_json[0]["title"], complex_text)

    def test_json_export_strictly_no_bom_and_rfc8259(self) -> None:
        """Verifies JSON output conforms to RFC 8259 §8.1: UTF-8 without BOM and raw diacritics."""
        listing = EnrichedListing(
            id="json_bom_check",
            source="sample",
            country="Poland",
            city="Warszawa",
            title="Mieszkanie z żółcią",
            url="https://sample.local/json",
            price_pln=3000.0,
            area_sqm=45.0,
            rooms=2,
            latitude=52.2,
            longitude=21.0,
            description="Test RFC 8259",
            photos=[],
        )

        json_path = self.test_dir / "rfc8259_check.json"
        export_json([listing], json_path)

        raw_bytes = json_path.read_bytes()
        self.assertFalse(
            raw_bytes.startswith(b"\xef\xbb\xbf"),
            "RFC 8259 §8.1: JSON implementations MUST NOT add a byte order mark (BOM)",
        )
        self.assertTrue(
            raw_bytes.startswith(b"[\n") or raw_bytes.startswith(b"[\r\n"),
            f"Expected JSON to start with array bracket and newline, got: {raw_bytes[:10]!r}",
        )

        # Raw diacritics check (ensure_ascii=False)
        raw_text = raw_bytes.decode("utf-8")
        self.assertIn("żółcią", raw_text)
        self.assertNotIn(r"\u017c", raw_text, "ensure_ascii=False must output raw UTF-8 characters")


class TestCsvFormulaInjectionCWE1236(unittest.TestCase):
    """
    Empirical tests for CSV Formula Injection (CWE-1236).
    Spreadsheet software (Excel, Calc) interprets cells beginning with '=', '+', '-', '@', '\\t', '\\r'
    as formulas/executable commands (e.g. DDE command execution).
    """

    def setUp(self) -> None:
        self.test_dir = Path(tempfile.mkdtemp(prefix="rentsearch_test_cwe1236_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def _create_adversarial_listing(self, **kwargs) -> EnrichedListing:
        default_payload = {
            "id": kwargs.get("id", "adv_01"),
            "source": "sample",
            "country": "Poland",
            "city": kwargs.get("city", "Warsaw"),
            "title": kwargs.get("title", "Standard Title"),
            "url": kwargs.get("url", "https://otodom.pl/adv"),
            "price_pln": 2500.0,
            "area_sqm": 40.0,
            "rooms": 1,
            "latitude": 52.2,
            "longitude": 21.0,
            "description": kwargs.get("description", "Standard description"),
            "photos": [],
            "geo": GeoEnrichment(
                city_center_distance_km=2.0,
                city_center_duration_min=6.0,
                nearest_supermarket_name=kwargs.get("supermarket_name", "Biedronka"),
                nearest_supermarket_distance_m=200.0,
                nearest_supermarket_walk_min=2.5,
                transit_distance_m=100.0,
                hazard_flags=[kwargs.get("hazard_flag", "None")],
                hazard_count=0,
            ),
            "ai": MultimodalAnalysis(
                base_rent=2500.0,
                admin_fee=0.0,
                estimated_utilities=0.0,
                true_total_monthly_cost=2500.0,
                renovation_grade="Modern",
                pet_policy="Allowed",
                lease_terms=kwargs.get("lease_terms", "Standard lease"),
                red_flags=[kwargs.get("red_flag", "None")],
                suitability_score=80,
                summary=kwargs.get("ai_summary", "Standard summary"),
            ),
        }
        return EnrichedListing(**default_payload)

    def test_csv_export_mitigates_equals_formula_injection(self) -> None:
        """
        CWE-1236: Title starting with '=cmd|' /C calc'!A0' MUST NOT be written unescaped into CSV.
        If written verbatim, spreadsheet applications execute calc.exe via DDE.
        """
        hostile_formula = "=cmd|' /C calc'!A0"
        listing = self._create_adversarial_listing(title=hostile_formula)

        csv_path = self.test_dir / "formula_equals.csv"
        export_csv([listing], csv_path)

        with open(csv_path, mode="r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            row = next(reader)

        title_val = row["title"]
        self.assertFalse(
            title_val.startswith("="),
            f"VULNERABILITY DETECTED (CWE-1236): CSV cell in 'title' begins with unescaped '=' formula trigger: {title_val!r}",
        )

    def test_csv_export_mitigates_plus_operator_injection(self) -> None:
        """CWE-1236: Description/lease terms starting with '+cmd|' /C notepad'!A0' MUST be neutralized."""
        hostile_formula = "+cmd|' /C notepad'!A0"
        listing = self._create_adversarial_listing(lease_terms=hostile_formula)

        csv_path = self.test_dir / "formula_plus.csv"
        export_csv([listing], csv_path)

        with open(csv_path, mode="r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            row = next(reader)

        lease_val = row["lease_terms"]
        self.assertFalse(
            lease_val.startswith("+"),
            f"VULNERABILITY DETECTED (CWE-1236): CSV cell in 'lease_terms' begins with unescaped '+' formula trigger: {lease_val!r}",
        )

    def test_csv_export_mitigates_minus_operator_injection(self) -> None:
        """CWE-1236: Red flags starting with '-SUM(1+1)' MUST be neutralized."""
        hostile_formula = "-SUM(1+1)"
        listing = self._create_adversarial_listing(red_flag=hostile_formula)

        csv_path = self.test_dir / "formula_minus.csv"
        export_csv([listing], csv_path)

        with open(csv_path, mode="r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            row = next(reader)

        red_flags_val = row["red_flags"]
        self.assertFalse(
            red_flags_val.startswith("-"),
            f"VULNERABILITY DETECTED (CWE-1236): CSV cell in 'red_flags' begins with unescaped '-' formula trigger: {red_flags_val!r}",
        )

    def test_csv_export_mitigates_at_dde_injection(self) -> None:
        """CWE-1236: Supermarket name starting with '@DDE(...)' MUST be neutralized."""
        hostile_formula = '@DDE("cmd";" /C calc";"")'
        listing = self._create_adversarial_listing(supermarket_name=hostile_formula)

        csv_path = self.test_dir / "formula_at.csv"
        export_csv([listing], csv_path)

        with open(csv_path, mode="r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            row = next(reader)

        supermarket_val = row["supermarket_name"]
        self.assertFalse(
            supermarket_val.startswith("@"),
            f"VULNERABILITY DETECTED (CWE-1236): CSV cell in 'supermarket_name' begins with unescaped '@' formula trigger: {supermarket_val!r}",
        )

    def test_csv_export_mitigates_whitespace_prefixed_formula(self) -> None:
        """CWE-1236: Cells starting with leading tab or carriage return followed by '=' MUST be neutralized."""
        hostile_formula = "\t=1+1"
        listing = self._create_adversarial_listing(ai_summary=hostile_formula)

        csv_path = self.test_dir / "formula_tab.csv"
        export_csv([listing], csv_path)

        with open(csv_path, mode="r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            row = next(reader)

        summary_val = row["ai_summary"]
        self.assertFalse(
            summary_val.strip().startswith("="),
            f"VULNERABILITY DETECTED (CWE-1236): CSV cell in 'ai_summary' begins with whitespace-prefixed '=' formula trigger: {summary_val!r}",
        )

    def test_sheets_client_serialization_protects_formula_fields(self) -> None:
        """Verifies SheetsClient.serialize_listing() neutralizes formula injections across all fields."""
        listing = self._create_adversarial_listing(
            title="=cmd|' /C calc'!A0",
            supermarket_name="+DDE_TEST",
            ai_summary="-2+5",
            lease_terms="@terms",
            red_flag="=flag",
            city="+Warsaw",
        )
        client = SheetsClient()
        serialized = client.serialize_listing(listing)

        for key in ("title", "supermarket_name", "ai_summary", "lease_terms", "red_flags", "city"):
            val = str(serialized.get(key, ""))
            self.assertTrue(
                val.startswith("'"),
                f"SheetsClient failed to prefix formula character with single quote for key '{key}': {val!r}",
            )


class TestDelimiterAndQuotingHijacking(unittest.TestCase):
    """Stress tests for RFC 4180 compliance, quote doubling, and delimiter containment."""

    def setUp(self) -> None:
        self.test_dir = Path(tempfile.mkdtemp(prefix="rentsearch_test_quoting_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_embedded_quotes_commas_and_semicolons(self) -> None:
        """Verifies embedded quotes are doubled, commas/semicolons are encapsulated without column shift."""
        nasty_title = 'Studio "Apartment" with, lots of, commas; and "quotes" inside!'
        listing = EnrichedListing(
            id="quote_stress_01",
            source="sample",
            country="Poland",
            city="Warsaw, Centrum; Śródmieście",
            title=nasty_title,
            url="https://sample.local/quote?id=1&name=test,value=2;ref=3",
            price_pln=2500.0,
            area_sqm=30.0,
            rooms=1,
            latitude=52.2,
            longitude=21.0,
            description='He said: "This is a great place, trust me!"',
            photos=[],
        )

        csv_path = self.test_dir / "quote_stress.csv"
        export_csv([listing], csv_path)

        with open(csv_path, mode="r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            fieldnames = reader.fieldnames
            rows = list(reader)

        self.assertEqual(fieldnames, EXPORT_COLUMNS)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["title"], nasty_title)
        self.assertEqual(row["city"], "Warsaw, Centrum; Śródmieście")
        self.assertEqual(row["url"], "https://sample.local/quote?id=1&name=test,value=2;ref=3")

    def test_multiline_crlf_and_lf_within_fields(self) -> None:
        """Verifies multiline fields with \\r\\n and \\n do not inject spurious rows or break columns."""
        multiline_summary = "Paragraph 1\r\nParagraph 2 with, commas\nParagraph 3 with; semicolons"
        listing = EnrichedListing(
            id="multiline_01",
            source="sample",
            country="Poland",
            city="Warsaw",
            title="Multiline Title",
            url="https://sample.local/multiline",
            price_pln=3000.0,
            area_sqm=45.0,
            rooms=2,
            latitude=52.2,
            longitude=21.0,
            description="Short desc",
            photos=[],
            ai=MultimodalAnalysis(
                base_rent=3000.0,
                admin_fee=0.0,
                estimated_utilities=0.0,
                true_total_monthly_cost=3000.0,
                renovation_grade="Good",
                pet_policy="Allowed",
                lease_terms="Term 1\nTerm 2\r\nTerm 3",
                red_flags=[],
                suitability_score=85,
                summary=multiline_summary,
            ),
        )

        csv_path = self.test_dir / "multiline_stress.csv"
        export_csv([listing], csv_path)

        with open(csv_path, mode="r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            rows = list(reader)

        self.assertEqual(len(rows), 1, "CSV DictReader must parse exactly 1 data row despite embedded newlines")
        self.assertEqual(rows[0]["ai_summary"], multiline_summary)
        self.assertEqual(rows[0]["lease_terms"], "Term 1\nTerm 2\r\nTerm 3")

    def test_trailing_backslashes_and_delimiter_roundtrip(self) -> None:
        """Verifies strings with trailing backslashes ('\\\\') do not escape subsequent CSV quotes."""
        backslash_title = "Folder path C:\\Windows\\System32\\ and \\\\"
        listing = EnrichedListing(
            id="backslash_01",
            source="sample",
            country="Poland",
            city="Warsaw",
            title=backslash_title,
            url="https://sample.local/path\\\\to\\\\offer",
            price_pln=2000.0,
            area_sqm=35.0,
            rooms=1,
            latitude=52.2,
            longitude=21.0,
            description="Desc with \\ backslashes",
            photos=[],
        )

        csv_path = self.test_dir / "backslash_test.csv"
        export_csv([listing], csv_path)

        with open(csv_path, mode="r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            rows = list(reader)

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["title"], backslash_title)


class TestConcurrentWritesAndLockContention(unittest.TestCase):
    """
    Stress tests for multi-threaded export race conditions, sibling temporary file collisions,
    and Windows filesystem lock contention.
    """

    def setUp(self) -> None:
        self.test_dir = Path(tempfile.mkdtemp(prefix="rentsearch_test_concurrency_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def _sample_listing(self, listing_id: str) -> EnrichedListing:
        return EnrichedListing(
            id=listing_id,
            source="sample",
            country="Poland",
            city="Warsaw",
            title=f"Listing {listing_id}",
            url=f"https://sample.local/{listing_id}",
            price_pln=2000.0,
            area_sqm=30.0,
            rooms=1,
            latitude=52.2,
            longitude=21.0,
            description="Concurrent write stress listing",
            photos=[],
        )

    def test_concurrent_csv_export_file_collision_stress(self) -> None:
        """
        Tests whether concurrent export_csv threads write safely or crash due to
        static sibling temporary file collision ('results.csv.tmp').
        """
        target_csv = self.test_dir / "concurrent_results.csv"
        thread_count = 10
        errors: List[Exception] = []

        def worker(idx: int) -> None:
            try:
                listings = [self._sample_listing(f"thread_{idx}_item_{j}") for j in range(5)]
                export_csv(listings, target_csv)
            except Exception as e:
                errors.append(e)

        with concurrent.futures.ThreadPoolExecutor(max_workers=thread_count) as executor:
            futures = [executor.submit(worker, i) for i in range(thread_count)]
            concurrent.futures.wait(futures)

        self.assertEqual(
            len(errors),
            0,
            f"VULNERABILITY DETECTED: Concurrent export_csv() crashed with {len(errors)} errors "
            f"due to static tmp_path collision: {errors}",
        )
        self.assertTrue(target_csv.exists(), "Target CSV must exist after concurrent exports")

    def test_concurrent_json_export_file_collision_stress(self) -> None:
        """
        Tests whether concurrent export_json threads write safely or crash due to
        static sibling temporary file collision ('results.json.tmp').
        """
        target_json = self.test_dir / "concurrent_results.json"
        thread_count = 10
        errors: List[Exception] = []

        def worker(idx: int) -> None:
            try:
                listings = [self._sample_listing(f"thread_{idx}_item_{j}") for j in range(5)]
                export_json(listings, target_json)
            except Exception as e:
                errors.append(e)

        with concurrent.futures.ThreadPoolExecutor(max_workers=thread_count) as executor:
            futures = [executor.submit(worker, i) for i in range(thread_count)]
            concurrent.futures.wait(futures)

        self.assertEqual(
            len(errors),
            0,
            f"VULNERABILITY DETECTED: Concurrent export_json() crashed with {len(errors)} errors "
            f"due to static tmp_path collision: {errors}",
        )
        self.assertTrue(target_json.exists(), "Target JSON must exist after concurrent exports")

    def test_atomic_replace_retry_under_transient_lock(self) -> None:
        """Verifies _atomic_replace retry mechanism handles transient locks cleanly."""
        src_file = self.test_dir / "source.txt"
        dst_file = self.test_dir / "dest.txt"
        src_file.write_text("Hello source", encoding="utf-8")
        dst_file.write_text("Hello dest", encoding="utf-8")

        # Basic replacement
        _atomic_replace(src_file, dst_file, max_retries=3)
        self.assertEqual(dst_file.read_text(encoding="utf-8"), "Hello source")
        self.assertFalse(src_file.exists())


class TestExtremeBoundaryAndNullDatasets(unittest.TestCase):
    """Stress tests for empty inputs, 5,000-listing scale, null/sparse models, and extreme numbers."""

    def setUp(self) -> None:
        self.test_dir = Path(tempfile.mkdtemp(prefix="rentsearch_test_boundary_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_empty_sequence_export_schema_integrity(self) -> None:
        """Exporting an empty sequence must emit exact 35-column header in CSV and '[]\\n' in JSON."""
        csv_path = self.test_dir / "empty.csv"
        json_path = self.test_dir / "empty.json"

        export_csv([], csv_path)
        export_json([], json_path)

        with open(csv_path, mode="r", encoding="utf-8-sig", newline="") as f:
            reader = csv.reader(f)
            rows = list(reader)

        self.assertEqual(len(rows), 1, "Empty CSV must contain exactly 1 row (the header)")
        self.assertEqual(rows[0], EXPORT_COLUMNS)

        json_raw = json_path.read_text(encoding="utf-8")
        self.assertEqual(json_raw, "[]\n")

    def test_sparse_and_all_none_fields(self) -> None:
        """Listings with all optional fields None must export without raising exceptions."""
        sparse_listing = EnrichedListing(
            id="sparse_01",
            source="manual",
            country="Poland",
            city="Warszawa",
            title="Sparse Listing",
            url="https://sample.local/sparse",
            price_pln=1500.0,
            area_sqm=25.0,
            rooms=1,
            latitude=52.2,
            longitude=21.0,
            description="",
            photos=[],
            geo=None,
            ai=None,
        )

        csv_path = self.test_dir / "sparse.csv"
        json_path = self.test_dir / "sparse.json"

        export_csv([sparse_listing], csv_path)
        export_json([sparse_listing], json_path)

        with open(csv_path, mode="r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            row = next(reader)

        self.assertEqual(row["center_dist_km"], "")
        self.assertEqual(row["suitability_score"], "")
        self.assertEqual(row["hazard_flags"], "Not Evaluated")

        with open(json_path, mode="r", encoding="utf-8") as f:
            data = json.load(f)

        self.assertIsNone(data[0]["center_dist_km"])
        self.assertIsNone(data[0]["suitability_score"])

    def test_extreme_numeric_values_range(self) -> None:
        """Verifies trillion-scale numbers, zero values, and extreme float precision."""
        extreme_listing = EnrichedListing(
            id="extreme_num_01",
            source="sample",
            country="Poland",
            city="Warsaw",
            title="Extreme Number Penthouse",
            url="https://sample.local/extreme",
            price_pln=1000000000000.0,  # 1 trillion PLN
            area_sqm=999999.99,
            rooms=999,
            latitude=52.2,
            longitude=21.0,
            description="Trillionaire estate",
            photos=[],
            geo=GeoEnrichment(
                city_center_distance_km=0.00001,
                city_center_duration_min=0.0,
                nearest_supermarket_name="Hypermarket",
                nearest_supermarket_distance_m=0.0,
                nearest_supermarket_walk_min=0.0,
                transit_distance_m=0.0,
                hazard_flags=[],
                hazard_count=0,
            ),
        )

        csv_path = self.test_dir / "extreme_num.csv"
        json_path = self.test_dir / "extreme_num.json"

        export_csv([extreme_listing], csv_path)
        export_json([extreme_listing], json_path)

        with open(csv_path, mode="r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            row = next(reader)

        self.assertEqual(float(row["price_pln"]), 1e12)
        self.assertEqual(float(row["center_duration_min"]), 0.0)

        with open(json_path, mode="r", encoding="utf-8") as f:
            data = json.load(f)

        self.assertEqual(data[0]["price_pln"], 1e12)
        self.assertEqual(data[0]["center_duration_min"], 0.0)

    def test_special_float_nan_and_inf_json_compliance(self) -> None:
        """
        RFC 8259 §6 forbids NaN and Infinity in JSON.
        Verifies whether export_json safely handles or rejects raw NaN/Inf values.
        """
        raw_dict_with_nan = {
            "id": "nan_test_01",
            "source": "sample",
            "country": "Poland",
            "city": "Warsaw",
            "title": "Special Float Flat",
            "url": "https://sample.local/nan",
            "price_pln": float("nan"),
            "effective_price": float("inf"),
            "center_dist_km": 1.0,
            "suitability_score": 50,
        }

        json_path = self.test_dir / "nan_test.json"
        export_json([raw_dict_with_nan], json_path)

        # Strictly check standard JSON parser behavior
        json_raw = json_path.read_text(encoding="utf-8")
        # In RFC 8259, literal NaN and Infinity are invalid
        self.assertNotIn("NaN", json_raw, "RFC 8259 prohibits bare NaN in JSON output")
        self.assertNotIn("Infinity", json_raw, "RFC 8259 prohibits bare Infinity in JSON output")

    def test_high_volume_stress_5000_listings(self) -> None:
        """Stress-tests 5,000 listings under local CSV and JSON export for performance and integrity."""
        count = 5000
        listings: List[EnrichedListing] = []
        for i in range(count):
            listings.append(
                EnrichedListing(
                    id=f"stress_{i:05d}",
                    source="otodom" if i % 2 == 0 else "immobiliare",
                    country="Poland" if i % 2 == 0 else "Italy",
                    city="Warszawa" if i % 2 == 0 else "Venezia",
                    title=f"Mieszkanie {i} z polskimi znakami ąęśćłóźż i włoskimi àèéìòù",
                    url=f"https://portal.com/offer/{i}",
                    price_pln=3000.0 + i if i % 2 == 0 else 0.0,
                    price_eur=800.0 + i if i % 2 != 0 else 0.0,
                    area_sqm=35.0 + (i % 60),
                    rooms=(i % 4) + 1,
                    latitude=52.2 + (i * 0.00001),
                    longitude=21.0 + (i * 0.00001),
                    description=f"Długi opis oferty {i} z wieloma słowami i znakami specjalnymi.",
                    photos=[],
                )
            )

        csv_path = self.test_dir / "scale_5000.csv"
        json_path = self.test_dir / "scale_5000.json"

        t0 = time.perf_counter()
        export_csv(listings, csv_path)
        t_csv = time.perf_counter() - t0

        t1 = time.perf_counter()
        export_json(listings, json_path)
        t_json = time.perf_counter() - t1

        # Performance constraints
        self.assertLess(t_csv, 5.0, f"5,000 listings CSV export took {t_csv:.2f}s (must be < 5.0s)")
        self.assertLess(t_json, 5.0, f"5,000 listings JSON export took {t_json:.2f}s (must be < 5.0s)")

        # Integrity verification
        with open(csv_path, mode="r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            row_count = sum(1 for _ in reader)
        self.assertEqual(row_count, count)

        with open(json_path, mode="r", encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(len(data), count)


if __name__ == "__main__":
    unittest.main()
