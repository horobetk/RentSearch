"""
Hermetic unit tests for GeminiClient (key masking, SSL cert caching, model cascade, structured extraction).
Zero external network calls.
"""

import os
import unittest
from unittest.mock import MagicMock, patch

from pydantic import BaseModel

from src.ai.gemini_client import (
    DEFAULT_MODEL_CASCADE,
    GeminiClient,
    _ensure_fast_ssl_cert,
)
from src.ai.rate_limiter import RateLimiter

try:
    from google.genai import errors
except ImportError:
    errors = None


class SampleResponseSchema(BaseModel):
    summary: str
    score: int


class CustomApiError(Exception):
    def __init__(self, message: str, code: int):
        super().__init__(message)
        self.code = code


class TestGeminiClient(unittest.TestCase):
    """Hermetic tests for GeminiClient."""

    def setUp(self):
        self.mock_limiter = RateLimiter(min_interval_sec=0.0, max_retries=1, base_backoff_sec=0.01)

    def test_ensure_fast_ssl_cert(self):
        """Verify SSL_CERT_FILE is set to a valid temp file."""
        _ensure_fast_ssl_cert()
        ssl_file = os.environ.get("SSL_CERT_FILE")
        self.assertIsNotNone(ssl_file)
        self.assertTrue(os.path.exists(ssl_file))

    def test_placeholder_api_keys_marked_unavailable(self):
        """Placeholder keys return is_available() == False."""
        placeholders = [
            "",
            "your_gemini_api_key_here",
            "none",
            "todo",
            "replace_me",
            "   ",
        ]
        for key in placeholders:
            client = GeminiClient(api_key=key, rate_limiter=self.mock_limiter)
            self.assertFalse(client.is_available(), f"Key '{key}' should be unavailable")
            self.assertIsNone(client._client)

    def test_valid_looking_key_initialization(self):
        """A non-placeholder API key initializes client and masks key in logs."""
        with patch("src.ai.gemini_client.genai.Client") as mock_genai_cls, patch("src.ai.gemini_client.logger.info") as mock_log:
            mock_genai_cls.return_value = MagicMock()
            client = GeminiClient(api_key="AIzaSyDummyValidApiKey12345678", rate_limiter=self.mock_limiter)

            self.assertTrue(client.is_available())
            mock_genai_cls.assert_called_once_with(api_key="AIzaSyDummyValidApiKey12345678")
            # Verify key masking in log
            logged_messages = " ".join([str(call_args[0][0]) for call_args in mock_log.call_args_list])
            self.assertIn("AIza...5678", logged_messages)
            self.assertNotIn("AIzaSyDummyValidApiKey12345678", logged_messages)

    def test_generate_structured_unavailable_client_raises(self):
        client = GeminiClient(api_key="", rate_limiter=self.mock_limiter)
        with self.assertRaises(RuntimeError):
            client.generate_structured(
                contents="test prompt",
                response_schema=SampleResponseSchema,
            )

    def test_generate_structured_with_parsed_object(self):
        """When Gemini returns an object in response.parsed, it is returned directly."""
        with patch("src.ai.gemini_client.genai.Client") as mock_genai_cls:
            mock_genai_instance = MagicMock()
            mock_genai_cls.return_value = mock_genai_instance

            client = GeminiClient(api_key="AIzaSyDummyKeyForTestingOnly12345", rate_limiter=self.mock_limiter)

            expected_obj = SampleResponseSchema(summary="Great property", score=85)
            mock_response = MagicMock(spec=["parsed", "text"])
            mock_response.parsed = expected_obj
            mock_response.text = None
            mock_genai_instance.models.generate_content.return_value = mock_response

            result = client.generate_structured(
                contents="test prompt",
                response_schema=SampleResponseSchema,
            )

            self.assertEqual(result, expected_obj)
            mock_genai_instance.models.generate_content.assert_called_once()

    def test_generate_structured_with_json_text_fallback(self):
        """When response.parsed is None, parses JSON from response.text."""
        with patch("src.ai.gemini_client.genai.Client") as mock_genai_cls:
            mock_genai_instance = MagicMock()
            mock_genai_cls.return_value = mock_genai_instance

            client = GeminiClient(api_key="AIzaSyDummyKeyForTestingOnly12345", rate_limiter=self.mock_limiter)

            mock_response = MagicMock(spec=["parsed", "text"])
            mock_response.parsed = None
            mock_response.text = '{"summary": "Decent place", "score": 75}'
            mock_genai_instance.models.generate_content.return_value = mock_response

            result = client.generate_structured(
                contents="test prompt",
                response_schema=SampleResponseSchema,
            )

            self.assertIsInstance(result, SampleResponseSchema)
            self.assertEqual(result.summary, "Decent place")
            self.assertEqual(result.score, 75)

    @patch("time.sleep")
    def test_model_cascade_on_404_and_503(self, mock_sleep):
        """Cascades through models when primary model returns 404 or 503."""
        with patch("src.ai.gemini_client.genai.Client") as mock_genai_cls:
            mock_genai_instance = MagicMock()
            mock_genai_cls.return_value = mock_genai_instance

            client = GeminiClient(api_key="AIzaSyDummyKeyForTestingOnly12345", rate_limiter=self.mock_limiter)

            err_404 = CustomApiError("Model gemini-3.5-flash not found (404)", code=404)

            success_response = MagicMock(spec=["parsed", "text"])
            success_response.parsed = SampleResponseSchema(summary="Fallback model worked", score=90)
            success_response.text = None

            # First model fails with 404, second model succeeds
            mock_genai_instance.models.generate_content.side_effect = [err_404, success_response]

            result = client.generate_structured(
                contents="test prompt",
                response_schema=SampleResponseSchema,
            )

            self.assertEqual(result.summary, "Fallback model worked")
            self.assertEqual(mock_genai_instance.models.generate_content.call_count, 2)
            # Verify called models in order
            first_call_model = mock_genai_instance.models.generate_content.call_args_list[0][1]["model"]
            second_call_model = mock_genai_instance.models.generate_content.call_args_list[1][1]["model"]
            self.assertEqual(first_call_model, client.model_cascade[0])
            self.assertEqual(second_call_model, client.model_cascade[1])

    @patch("time.sleep")
    def test_all_cascade_models_fail_raises_runtime_error(self, mock_sleep):
        """When all models in cascade fail, raises RuntimeError."""
        with patch("src.ai.gemini_client.genai.Client") as mock_genai_cls:
            mock_genai_instance = MagicMock()
            mock_genai_cls.return_value = mock_genai_instance

            client = GeminiClient(api_key="AIzaSyDummyKeyForTestingOnly12345", rate_limiter=self.mock_limiter)

            err_503 = CustomApiError("Service Unavailable (503)", code=503)
            mock_genai_instance.models.generate_content.side_effect = err_503

            with self.assertRaises(RuntimeError) as ctx:
                client.generate_structured(
                    contents="test prompt",
                    response_schema=SampleResponseSchema,
                )

            self.assertIn("All Gemini models in cascade failed", str(ctx.exception))
            # Each model in cascade was attempted (1 attempt + 1 retry per model because max_retries=1)
            total_expected_attempts = len(client.model_cascade) * (self.mock_limiter.max_retries + 1)
            self.assertEqual(mock_genai_instance.models.generate_content.call_count, total_expected_attempts)


if __name__ == "__main__":
    unittest.main()
