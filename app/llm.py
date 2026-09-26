from __future__ import annotations

import json
from typing import Any
from urllib import error, request

from app.config import Settings


class LLMError(RuntimeError):
    pass


class LLMClient:
    """Small Gemini/OpenAI-compatible client; no provider SDK required."""

    def __init__(self, settings: Settings):
        self.settings = settings

    @property
    def available(self) -> bool:
        return self.settings.llm_enabled and bool(self.settings.llm_api_key)

    def generate_json(self, system: str, user: str) -> dict[str, Any]:
        if not self.available:
            raise LLMError("LLM is disabled or VERA_LLM_API_KEY is missing")

        if self.settings.llm_provider == "gemini":
            return self._generate_gemini_json(system, user)
        if self.settings.llm_provider == "openai_compatible":
            return self._generate_openai_json(system, user)
        raise LLMError(f"Unsupported LLM provider: {self.settings.llm_provider}")

    def _generate_gemini_json(self, system: str, user: str) -> dict[str, Any]:
        payload = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": user}]}],
            "generationConfig": {
                "temperature": 0,
                "maxOutputTokens": 600,
                "responseMimeType": "application/json",
                "responseSchema": {
                    "type": "OBJECT",
                    "properties": {"body": {"type": "STRING"}},
                    "required": ["body"],
                },
            },
        }
        req = request.Request(
            f"{self.settings.llm_base_url}/models/{self.settings.llm_model}:generateContent",
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={
                "x-goog-api-key": self.settings.llm_api_key,
                "Content-Type": "application/json",
            },
        )
        try:
            with request.urlopen(req, timeout=self.settings.llm_timeout_seconds) as response:
                data = json.loads(response.read().decode("utf-8"))
            parts = data["candidates"][0]["content"]["parts"]
            content = "".join(str(part.get("text", "")) for part in parts)
            return json.loads(content)
        except (error.URLError, error.HTTPError, TimeoutError, KeyError, IndexError, json.JSONDecodeError) as exc:
            raise LLMError(str(exc)) from exc

    def _generate_openai_json(self, system: str, user: str) -> dict[str, Any]:

        payload = {
            "model": self.settings.llm_model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": 0,
            "max_tokens": 600,
            "response_format": {"type": "json_object"},
        }
        req = request.Request(
            f"{self.settings.llm_base_url}/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={
                "Authorization": f"Bearer {self.settings.llm_api_key}",
                "Content-Type": "application/json",
            },
        )
        try:
            with request.urlopen(req, timeout=self.settings.llm_timeout_seconds) as response:
                data = json.loads(response.read().decode("utf-8"))
            content = data["choices"][0]["message"]["content"]
            return json.loads(content)
        except (error.URLError, error.HTTPError, TimeoutError, KeyError, IndexError, json.JSONDecodeError) as exc:
            raise LLMError(str(exc)) from exc

