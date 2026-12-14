from __future__ import annotations

from unittest.mock import patch

import httpx
import pytest

from app.config import Settings
from app.llm import LLMClient, LLMError


def test_native_gemini_request_and_structured_response():
    settings = Settings(
        db_path=":memory:",
        llm_enabled=True,
        llm_provider="gemini",
        llm_api_key="test-key",
        llm_model="gemini-3.5-flash-lite",
        llm_base_url="https://generativelanguage.googleapis.com/v1beta",
    )
    provider = LLMClient(settings)
    response = httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": '{"body":"Grounded message"}'}]}}]},
                              request=httpx.Request("POST", settings.llm_base_url))
    with patch.object(provider._http, "post", return_value=response) as mocked:
        result = provider.generate_json("system", "user")
    provider.close()

    assert result == {"body": "Grounded message"}
    assert mocked.call_args.args[0].endswith("/models/gemini-3.5-flash-lite:generateContent")
    assert mocked.call_args.kwargs["headers"]["x-goog-api-key"] == "test-key"
    sent = mocked.call_args.kwargs["json"]
    assert sent["generationConfig"]["responseMimeType"] == "application/json"


@pytest.mark.parametrize("payload,status", [("[]", 200), ("null", 200), ("{}", 429)])
def test_openai_compatible_rejects_invalid_shapes_and_rate_limit(payload, status):
    provider = LLMClient(Settings(llm_enabled=True, llm_provider="openai_compatible", llm_api_key="fake",
                                  llm_base_url="https://example.test/v1"))
    response = httpx.Response(status, json={"choices": [{"message": {"content": payload}}]},
                              request=httpx.Request("POST", "https://example.test/v1/chat/completions"))
    with patch.object(provider._http, "post", return_value=response):
        with pytest.raises(LLMError):
            provider.generate_json("system", "user")
    provider.close()


@pytest.mark.parametrize(("status", "retry_after_header", "expected_calls"), [
    (503, None, 2), (429, "0", 2), (429, None, 1), (429, "60", 1), (403, None, 1),
])
def test_gemini_retry_respects_provider_status_and_request_budget(status, retry_after_header, expected_calls):
    provider = LLMClient(Settings(llm_enabled=True, llm_api_key="test-key"))
    request = httpx.Request("POST", provider.settings.llm_base_url)
    headers = {"Retry-After": retry_after_header} if retry_after_header is not None else {}
    failed = httpx.Response(status, request=request, headers=headers)
    recovered = httpx.Response(200, request=request, json={"candidates": [{"content": {"parts": [{"text": "{}"}]}}]})
    with patch.object(provider._http, "post", side_effect=[failed, recovered]) as post, patch("app.llm.time.sleep"):
        if expected_calls == 2:
            assert provider.generate_json("system", "request", timeout=2) == {}
        else:
            with pytest.raises(LLMError):
                provider.generate_json("system", "request", timeout=2)
        assert post.call_count == expected_calls
    provider.close()
