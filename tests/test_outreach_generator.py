"""Unit tests for Landlord Outreach Message Generator."""

import unittest
from src.telegram.outreach_generator import OutreachGenerator, DEFAULT_TEMPLATES


class TestOutreachGenerator(unittest.TestCase):
    def setUp(self):
        self.gen = OutreachGenerator(
            tenant_name="Kirill",
            people_count=1,
            has_pets=False,
            move_in_date="1st of next month",
        )

    def test_polish_outreach_generation(self):
        msg = self.gen.generate_message(
            title="Mieszkanie 2-pokojowe Śródmieście",
            country="Poland",
            city="Warszawa",
        )
        self.assertIn("Dzień dobry!", msg)
        self.assertIn("Mieszkanie 2-pokojowe Śródmieście", msg)
        self.assertIn("Kirill", msg)
        self.assertIn("1 osoby", msg)
        self.assertIn("bez zwierząt", msg)
        self.assertIn("obejrzenie mieszkania", msg)

    def test_italian_outreach_generation(self):
        msg = self.gen.generate_message(
            title="Trilocale ristrutturato a Mestre",
            country="Italy",
            city="Venezia",
        )
        self.assertIn("Buongiorno!", msg)
        self.assertIn("Trilocale ristrutturato a Mestre", msg)
        self.assertIn("Kirill", msg)
        self.assertIn("1 persona", msg)
        self.assertIn("senza animali", msg)
        self.assertIn("concordare una visita", msg)

    def test_english_fallback_generation(self):
        msg = self.gen.generate_message(
            title="Sunny Flat in Berlin",
            country="Germany",
            city="Berlin",
        )
        self.assertIn("Hello!", msg)
        self.assertIn("Sunny Flat in Berlin", msg)
        self.assertIn("Kirill", msg)
        self.assertIn("1 person", msg)
        self.assertIn("arrange an in-person or virtual viewing", msg)

    def test_custom_parameters(self):
        gen2 = OutreachGenerator(tenant_name="Anna", people_count=2, has_pets=True)
        msg = gen2.generate_message(
            title="Appartamento vista canale",
            country="Italy",
            city="Venezia",
        )
        self.assertIn("2 persone", msg)
        self.assertIn("con animali domestici", msg)
        self.assertIn("Anna", msg)


if __name__ == "__main__":
    unittest.main()

