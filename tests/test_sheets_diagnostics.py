"""Unit tests for SheetsClient diagnostics and test_webhook_connection."""

import unittest
from unittest.mock import MagicMock, patch
from src.export.sheets_client import SheetsClient


class TestSheetsDiagnostics(unittest.TestCase):
    def test_unconfigured_webhook(self):
        client = SheetsClient(webhook_url="")
        res = client.test_webhook_connection()
        self.assertFalse(res["ok"])
        self.assertIn("not configured", res["error"])

    def test_placeholder_webhook(self):
        client = SheetsClient(webhook_url="https://script.google.com/macros/s/YOUR_DEPLOYMENT_ID/exec")
        res = client.test_webhook_connection()
        self.assertFalse(res["ok"])
        self.assertIn("not configured", res["error"])

    def test_invalid_scheme_webhook(self):
        client = SheetsClient(webhook_url="invalid_url_without_http")
        res = client.test_webhook_connection()
        self.assertFalse(res["ok"])
        self.assertIn("Invalid Webhook URL", res["error"])

    @patch.object(SheetsClient, "_post_with_retries")
    def test_successful_webhook_test(self, mock_post):
        mock_post.return_value = {"status": "success", "rows_added": 1}
        client = SheetsClient(webhook_url="https://script.google.com/macros/s/AKfycbyRealTestID123/exec")
        res = client.test_webhook_connection()
        self.assertTrue(res["ok"])
        self.assertEqual(res["result"]["rows_added"], 1)


if __name__ == "__main__":
    unittest.main()

