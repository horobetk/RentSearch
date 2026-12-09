"""Unit and integration tests for TelegramBotClient and TelegramDispatcher."""

import unittest
from html.parser import HTMLParser
from unittest.mock import MagicMock
from src.models.listing import (
    EnrichedListing,
    GeoEnrichment,
    MultimodalAnalysis,
    RentalListing,
    RenovationGrade,
    PetPolicy,
)
from src.telegram.bot_client import TelegramBotClient
from src.telegram.dispatcher import TelegramDispatcher


class TestTelegramClient(unittest.TestCase):
    def setUp(self):
        self.mock_client = TelegramBotClient(
            bot_token="test_token_123",
            chat_id="123456789",
            webapp_url="https://rentsearch.local/webapp",
            mock_mode=True,
        )
        raw_listing = RentalListing(
            id="test_listing_01",
            source="test",
            country="Poland",
            city="Warszawa",
            title="Apartament przy Chmielnej",
            description="Piękne jasne mieszkanie w centrum przy ulicy Chmielnej.",
            url="https://rentsearch.local/listings/01",
            price_pln=3500.0,
            currency="PLN",
            admin_fee=600.0,
            area_sqm=50.0,
            rooms=2,
            latitude=52.2325,
            longitude=21.0115,
            photos=["https://example.com/photo1.jpg"],
        )

        geo = GeoEnrichment(
            city_center_distance_km=0.5,
            city_center_duration_min=1.2,
            transit_duration_min=14.0,
            nearest_supermarket_name="Biedronka",
            nearest_supermarket_distance_m=200.0,
            nearest_supermarket_walk_min=3.0,
            parks_count_within_1km=3,
            transit_distance_m=150.0,
            hazard_flags=[],
            hazard_count=0,
        )

        ai = MultimodalAnalysis(
            base_rent=3500.0,
            admin_fee=600.0,
            estimated_utilities=100.0,
            true_total_monthly_cost=4200.0,
            renovation_grade=RenovationGrade.MODERN.value,
            pet_policy=PetPolicy.ALLOWED.value,
            lease_terms="Standard 12 months",
            suitability_score=88,
            summary="Modern 2-room flat in central Warsaw.",
        )

        self.listing = EnrichedListing(
            **raw_listing.model_dump(),
            geo=geo,
            ai=ai,
        )

    def test_is_configured_without_chat_id(self):
        """Test R2.1: is_configured does not require chat_id, only a valid bot_token."""
        client = TelegramBotClient(bot_token="123456789:ABCdefGHIjklMNOpqrsTUVwxyz", chat_id="")
        self.assertTrue(client.is_configured())
        self.assertFalse(client.mock_mode)

        # Placeholder token should not be configured
        client_ph = TelegramBotClient(bot_token="your_bot_token", chat_id="")
        self.assertFalse(client_ph.is_configured())

        # Empty token should not be configured
        client_empty = TelegramBotClient(bot_token="", chat_id="12345")
        self.assertFalse(client_empty.is_configured())

    def test_caption_formatting_and_dual_commute(self):
        """Test R6.3: Caption renders both driving and public transit times."""
        caption = self.mock_client.build_card_caption(self.listing)
        self.assertIn("🟢 <b>AI Score: 88/100</b>", caption)
        self.assertIn("Apartament przy Chmielnej", caption)
        self.assertIn("4,200 PLN", caption)
        self.assertIn("Biedronka", caption)
        self.assertIn("Modern", caption)
        self.assertIn("🚗 На авто: 1 мин | 🚌 Общ. транспортом: 14 мин", caption)

    def test_caption_fallback_transit_commute(self):
        """When transit duration is missing, it is estimated so both metrics appear."""
        dump = self.listing.model_dump()
        dump["geo"]["transit_duration_min"] = None
        listing_no_transit = EnrichedListing(**dump)
        caption = self.mock_client.build_card_caption(listing_no_transit)
        self.assertIn("🚗 На авто:", caption)
        self.assertIn("🚌 Общ. транспортом:", caption)

    def test_caption_omits_duplicate_structured_fields_after_bulb(self):
        """Test R5.4: Redundant structured text after bulb icon is removed."""
        listing_dict = self.listing.model_dump()
        listing_dict["ai_summary"] = (
            "Warsaw: lokal 2-pokojowy (50.0 m²), standard Modern. "
            "Szacowany całkowity koszt miesięczny: 4200 PLN. "
            "Cicha i spokojna okolica, balkon na południe."
        )
        caption = self.mock_client.build_card_caption(listing_dict)
        self.assertIn("💡", caption)
        self.assertIn("Cicha i spokojna okolica, balkon na południe", caption)
        # Verify duplicated cost and rooms are not repeated inside the bulb text
        bulb_section = caption.split("💡")[1]
        self.assertNotIn("4200 PLN", bulb_section)
        self.assertNotIn("2-pokojowy", bulb_section)

    def test_inline_keyboard_structure(self):
        """Test R5.1-R5.4: Overhauled 2x2 keyboard layout without standalone copy button."""
        kb = self.mock_client.build_inline_keyboard(self.listing)
        buttons = kb.get("inline_keyboard", [])
        self.assertTrue(len(buttons) >= 2)

        # Row 1: Inspect link (direct URL) & Favorite callback
        self.assertEqual(buttons[0][0]["text"], "🔗 Осмотреть")
        self.assertEqual(buttons[0][0]["url"], self.listing.url)
        self.assertNotIn("callback_data", buttons[0][0])

        self.assertEqual(buttons[0][1]["text"], "❤️ В избранное")
        self.assertEqual(buttons[0][1]["callback_data"], f"fav:{self.listing.id}")

        # Row 2: Pass/Archive callback & Direct seller contact link
        self.assertEqual(buttons[1][0]["text"], "👎 Пропустить")
        self.assertEqual(buttons[1][0]["callback_data"], f"pass:{self.listing.id}")

        self.assertEqual(buttons[1][1]["text"], "💬 Написать продавцу на сайте")
        self.assertEqual(buttons[1][1]["url"], self.listing.url)

        # Ensure standalone copy button is absent
        all_texts = [b["text"] for row in buttons for b in row]
        self.assertNotIn("📋 Скопировать сообщение для продавца", all_texts)

    def test_edit_message_text(self):
        """Test R2.1: edit_message_text calls Telegram API properly."""
        res = self.mock_client.edit_message_text(
            chat_id="12345",
            message_id=999,
            text="Updated text",
            reply_markup={"inline_keyboard": []},
        )
        self.assertTrue(res.get("ok"))

    def test_edit_message_caption(self):
        """Test R2.1: edit_message_caption calls Telegram API properly."""
        res = self.mock_client.edit_message_caption(
            chat_id="12345",
            message_id=999,
            caption="Updated caption",
            reply_markup=None,
        )
        self.assertTrue(res.get("ok"))

    def test_edit_message_reply_markup(self):
        """Test R2.1: edit_message_reply_markup calls Telegram API properly."""
        res = self.mock_client.edit_message_reply_markup(
            chat_id="12345",
            message_id=999,
            reply_markup={"inline_keyboard": []},
        )
        self.assertTrue(res.get("ok"))

    def test_answer_callback_query(self):
        """Test R2.1: answer_callback_query immediately dismisses client loading state."""
        res = self.mock_client.answer_callback_query("query_123", text="Alert!", show_alert=True)
        self.assertTrue(res.get("ok"))

    def test_wishlist_entry_and_messages_formatting(self):
        """Test R4.1: Compact mobile formatting for wishlist listings."""
        item = {
            "title": "Apartament Wilanów",
            "country": "Poland",
            "currency": "PLN",
            "price_pln": 3800.0,
            "center_duration_min": 25.0,
            "transit_duration_min": 35.0,
            "url": "https://example.com/wilanow",
        }
        single = self.mock_client.format_wishlist_entry(item)
        self.assertIn("❤️ <b>Apartament Wilanów</b>", single)
        self.assertIn("3,800 PLN", single)
        self.assertIn("🚗 ~25 мин", single)
        self.assertIn("🚌 ~35 мин", single)
        self.assertIn("https://example.com/wilanow", single)

        msgs = self.mock_client.format_wishlist_messages([item])
        self.assertEqual(len(msgs), 1)
        self.assertIn("Ваш список избранных квартир:", msgs[0])
        self.assertIn("Apartament Wilanów", msgs[0])

    def test_send_listing_card_mock(self):
        res = self.mock_client.send_listing_card(self.listing)
        self.assertTrue(res.get("ok"))
        self.assertTrue(res.get("result", {}).get("mock"))

    def test_dispatcher_filtering(self):
        dispatcher = TelegramDispatcher(bot_client=self.mock_client, min_score=70)
        low_ai = MultimodalAnalysis(**{**self.listing.ai.model_dump(), "suitability_score": 50})
        dump = self.listing.model_dump()
        dump["id"] = "low_01"
        dump["ai"] = low_ai
        low_score_listing = EnrichedListing(**dump)
        stats = dispatcher.dispatch([self.listing, low_score_listing])
        self.assertEqual(stats["total_evaluated"], 2)
        self.assertEqual(stats["dispatched"], 1)
        self.assertEqual(stats["skipped_below_score"], 1)

    def test_caption_truncation_preserves_valid_html_tags(self):
        """Test Challenger 2: Captions > 1024 chars are safely truncated without unclosed tags."""
        class TagValidator(HTMLParser):
            def __init__(self):
                super().__init__()
                self.stack = []
                self.errors = []

            def handle_starttag(self, tag, attrs):
                self.stack.append(tag)

            def handle_endtag(self, tag):
                if not self.stack:
                    self.errors.append(f"Unexpected end tag </{tag}>")
                elif self.stack[-1] == tag:
                    self.stack.pop()
                else:
                    self.errors.append(f"Mismatched end tag </{tag}>, expected </{self.stack[-1]}>")

        adversarial_listing = {
            "title": "Apartament " + "Bardzo Długi Tytuł "*30,
            "city": "Warszawa",
            "price_pln": 5000.0,
            "center_duration_min": 15.0,
            "transit_duration_min": 25.0,
            "hazard_flags": ["Hałas", "Smog"],
            "ai_summary": "💡 " + "Bardzo ładne mieszkanie po generalnym remoncie w cichej okolicy. "*30,
        }
        caption = self.mock_client.build_card_caption(adversarial_listing)
        self.assertLessEqual(len(caption), 1024)
        self.assertTrue(caption.endswith("...</i>") or caption.endswith("...</b>") or caption.endswith("..."))

        validator = TagValidator()
        validator.feed(caption)
        validator.close()

        self.assertEqual(len(validator.errors), 0, f"HTML parse errors found: {validator.errors}")
        self.assertEqual(len(validator.stack), 0, f"Unclosed tags remaining: {validator.stack}")

    def test_wishlist_entry_escapes_url_attributes(self):
        """Test Challenger 2: Wishlist entry URL attributes are safely escaped."""
        item = {
            "title": "Apartament Test",
            "country": "Poland",
            "currency": "PLN",
            "price_pln": 3000.0,
            "url": "https://example.com/offer?id=123&foo=bar'onclick='alert(1)'\"test\"",
        }
        entry = self.mock_client.format_wishlist_entry(item)
        self.assertIn('href="https://example.com/offer?id=123&amp;foo=bar&#x27;onclick=&#x27;alert(1)&#x27;&quot;test&quot;"', entry)
        self.assertNotIn("onclick='alert", entry)


if __name__ == "__main__":
    unittest.main()
