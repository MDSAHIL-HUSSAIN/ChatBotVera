from __future__ import annotations

import json
from unittest.mock import patch

from app.config import Settings
from app.llm import LLMClient


class FakeResponse:
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def read(self):
        return json.dumps(
            {
                "candidates": [
                    {"content": {"parts": [{"text": '{"body":"Grounded message"}'}]}}
                ]
            }
        ).encode("utf-8")


def test_native_gemini_request_and_structured_response():
    settings = Settings(
        db_path=":memory:",
        llm_enabled=True,
        llm_provider="gemini",
        llm_api_key="test-key",
        llm_model="gemini-3.5-flash-lite",
        llm_base_url="https://generativelanguage.googleapis.com/v1beta",
    )
    with patch("app.llm.request.urlopen", return_value=FakeResponse()) as mocked:
        result = LLMClient(settings).generate_json("system", "user")

    assert result == {"body": "Grounded message"}
    request_object = mocked.call_args.args[0]
    assert request_object.full_url.endswith("/models/gemini-3.5-flash-lite:generateContent")
    assert request_object.headers["X-goog-api-key"] == "test-key"
    sent = json.loads(request_object.data.decode("utf-8"))
    assert sent["generationConfig"]["responseMimeType"] == "application/json"
