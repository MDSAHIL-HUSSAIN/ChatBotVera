from __future__ import annotations

import json
import time
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError as FutureTimeout
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from random import uniform
from threading import BoundedSemaphore, Lock
from typing import Any

import httpx

from app.config import Settings


class LLMError(RuntimeError):
    pass


def retry_after(value: str | None) -> float | None:
    if not value:
        return None
    try:
        if value.isascii() and value.isdecimal():
            return float(int(value))
        when = parsedate_to_datetime(value)
        return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError, OverflowError):
        return None


class LLMClient:
    """Small Gemini/OpenAI-compatible client; no provider SDK required."""

    def __init__(self, settings: Settings, max_output_tokens: int = 600):
        self.settings = settings
        self.max_output_tokens = max_output_tokens
        self._pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="vera-llm")
        self._slots = BoundedSemaphore(3)
        self._http = httpx.Client(limits=httpx.Limits(max_connections=3, max_keepalive_connections=3), follow_redirects=False)
        self._usage_lock = Lock()
        self._usage = {"calls": 0, "input_tokens": 0, "output_tokens": 0}

    @property
    def available(self) -> bool:
        return (self.settings.llm_enabled and bool(self.settings.llm_api_key)
                and self.settings.llm_provider in {"gemini", "openai_compatible"})

    def close(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)
        self._http.close()

    def usage(self) -> dict[str, int]:
        with self._usage_lock:
            return self._usage.copy()

    def _record_tokens(self, data: dict, input_key: str, output_key: str) -> None:
        with self._usage_lock:
            for key, metric in ((input_key, "input_tokens"), (output_key, "output_tokens")):
                value = data.get(key, 0)
                if isinstance(value, int) and value >= 0:
                    self._usage[metric] += value

    def submit_json(self, system: str, user: str, deadline: float, schema: dict) -> Future | None:
        timeout = min(self.settings.llm_timeout_seconds, 8.0, deadline - time.monotonic())
        if not self.available or timeout <= 0 or not self._slots.acquire(blocking=False):
            return None
        try:
            future = self._pool.submit(self.generate_json, system, user, timeout=timeout, schema=schema)
        except BaseException:
            self._slots.release()
            raise
        future.add_done_callback(lambda _: self._slots.release())
        return future

    @staticmethod
    def result(future: Future | None, deadline: float) -> dict | None:
        if future is None:
            return None
        try:
            return future.result(timeout=max(0, deadline - time.monotonic()))
        except (FutureTimeout, LLMError):
            future.cancel()
            return None

    def generate_json(self, system: str, user: str, *, timeout: float | None = None, schema: dict | None = None) -> dict[str, Any]:
        if not self.available:
            raise LLMError("LLM is disabled or VERA_LLM_API_KEY is missing")

        timeout = self.settings.llm_timeout_seconds if timeout is None else timeout
        with self._usage_lock:
            self._usage["calls"] += 1
        if self.settings.llm_provider == "gemini":
            value = self._generate_gemini_json(system, user, timeout, schema)
        else:
            value = self._generate_openai_json(system, user, timeout)
        if not isinstance(value, dict):
            raise LLMError("Model response must be a JSON object")
        return value

    def _generate_gemini_json(self, system: str, user: str, timeout: float, schema: dict | None) -> dict[str, Any]:
        payload = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": user}]}],
            "generationConfig": {
                "temperature": 0,
                "maxOutputTokens": self.max_output_tokens,
                "responseMimeType": "application/json",
                "responseSchema": schema or {
                    "type": "OBJECT",
                    "properties": {"body": {"type": "STRING"}},
                    "required": ["body"],
                },
            },
        }
        try:
            deadline = time.monotonic() + timeout
            for attempt in range(3):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise LLMError("Gemini request budget exhausted")
                response = self._http.post(
                    f"{self.settings.llm_base_url}/models/{self.settings.llm_model}:generateContent", json=payload,
                    headers={"x-goog-api-key": self.settings.llm_api_key}, timeout=remaining,
                )
                if response.status_code not in {429, 502, 503, 504} or attempt == 2:
                    break
                advised = retry_after(response.headers.get("Retry-After"))
                if response.status_code == 429 and advised is None:
                    break
                delay = max(advised or 0.0, 0.2 * 2 ** attempt + uniform(0, 0.1))
                if deadline - time.monotonic() <= delay + 0.25:
                    break
                time.sleep(delay)
            data = response.raise_for_status().json()
            self._record_tokens(data.get("usageMetadata") or {}, "promptTokenCount", "candidatesTokenCount")
            parts = data["candidates"][0]["content"]["parts"]
            content = "".join(str(part.get("text", "")) for part in parts)
            return json.loads(content)
        except (httpx.HTTPError, OSError, KeyError, IndexError, ValueError, TypeError, AttributeError) as exc:
            raise LLMError(f"Gemini request failed ({type(exc).__name__})") from exc

    def _generate_openai_json(self, system: str, user: str, timeout: float) -> dict[str, Any]:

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
        try:
            response = self._http.post(f"{self.settings.llm_base_url}/chat/completions", json=payload,
                                       headers={"Authorization": f"Bearer {self.settings.llm_api_key}"}, timeout=timeout)
            data = response.raise_for_status().json()
            self._record_tokens(data.get("usage") or {}, "prompt_tokens", "completion_tokens")
            content = data["choices"][0]["message"]["content"]
            return json.loads(content)
        except (httpx.HTTPError, OSError, KeyError, IndexError, ValueError, TypeError, AttributeError) as exc:
            raise LLMError(f"OpenAI-compatible request failed ({type(exc).__name__})") from exc

