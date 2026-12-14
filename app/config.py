from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path


def _bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    db_path: str = "data/vera.db"
    max_actions_per_tick: int = 5
    max_outreach_per_merchant_24h: int = 3
    max_outreach_per_recipient_24h: int = 2
    allow_urls: bool = False
    enable_teardown: bool = True
    teardown_token: str = ""
    session_idle_seconds: int = 7200
    team_name: str = "Vera Decision Agent"
    team_members: tuple[str, ...] = ("Candidate",)
    contact_email: str = "candidate@example.com"
    version: str = "2.1.0"
    submitted_at: str = ""
    llm_enabled: bool = False
    llm_provider: str = "gemini"
    llm_api_key: str = ""
    llm_model: str = "gemini-3.5-flash-lite"
    llm_base_url: str = "https://generativelanguage.googleapis.com/v1beta"
    llm_timeout_seconds: float = 8.0
    request_timeout_seconds: float = 12.0
    customer_trigger_scopes: tuple[tuple[str, tuple[str, ...]], ...] = ()

    @classmethod
    def from_env(cls) -> "Settings":
        members = tuple(
            value.strip()
            for value in os.getenv("VERA_TEAM_MEMBERS", "Candidate").split(",")
            if value.strip()
        )
        trigger_scopes = json.loads(os.getenv("VERA_CUSTOMER_TRIGGER_SCOPES", "{}"))
        if not isinstance(trigger_scopes, dict) or any(
            not isinstance(scopes, list) or not scopes or any(not isinstance(scope, str) or not scope.strip() for scope in scopes)
            for scopes in trigger_scopes.values()
        ):
            raise ValueError("VERA_CUSTOMER_TRIGGER_SCOPES must map a trigger kind to a nonempty list of consent scopes")
        return cls(
            db_path=os.getenv("VERA_DB_PATH", "data/vera.db"),
            max_actions_per_tick=int(os.getenv("VERA_MAX_ACTIONS_PER_TICK", "5")),
            max_outreach_per_merchant_24h=int(
                os.getenv("VERA_MAX_OUTREACH_PER_MERCHANT_24H", "3")
            ),
            max_outreach_per_recipient_24h=int(os.getenv("VERA_MAX_OUTREACH_PER_RECIPIENT_24H", "2")),
            allow_urls=_bool("VERA_ALLOW_URLS", False),
            enable_teardown=_bool("VERA_ENABLE_TEARDOWN", True),
            teardown_token=os.getenv("VERA_TEARDOWN_TOKEN", ""),
            session_idle_seconds=int(os.getenv("VERA_SESSION_IDLE_SECONDS", "7200")),
            team_name=os.getenv("VERA_TEAM_NAME", "Vera Decision Agent"),
            team_members=members or ("Candidate",),
            contact_email=os.getenv("VERA_CONTACT_EMAIL", "candidate@example.com"),
            version=os.getenv("VERA_VERSION", "2.1.0"),
            submitted_at=os.getenv("VERA_SUBMITTED_AT", ""),
            llm_enabled=_bool("VERA_LLM_ENABLED", False),
            llm_provider=os.getenv("VERA_LLM_PROVIDER", "gemini").strip().lower(),
            llm_api_key=os.getenv("VERA_LLM_API_KEY") or os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY", ""),
            llm_model=os.getenv("VERA_LLM_MODEL", "gemini-3.5-flash-lite"),
            llm_base_url=os.getenv(
                "VERA_LLM_BASE_URL", "https://generativelanguage.googleapis.com/v1beta"
            ).rstrip("/"),
            llm_timeout_seconds=float(os.getenv("VERA_LLM_TIMEOUT_SECONDS", "8")),
            request_timeout_seconds=float(os.getenv("VERA_REQUEST_TIMEOUT_SECONDS", "12")),
            customer_trigger_scopes=tuple((kind, tuple(scopes)) for kind, scopes in trigger_scopes.items()),
        )

    def ensure_directories(self) -> None:
        if self.db_path == ":memory:":
            return
        Path(self.db_path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)

