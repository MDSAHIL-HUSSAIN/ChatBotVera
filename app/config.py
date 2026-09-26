from __future__ import annotations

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
    allow_urls: bool = False
    enable_teardown: bool = True
    team_name: str = "Vera Decision Agent"
    team_members: tuple[str, ...] = ("Candidate",)
    contact_email: str = "candidate@example.com"
    version: str = "1.0.0"
    llm_enabled: bool = False
    llm_provider: str = "gemini"
    llm_api_key: str = ""
    llm_model: str = "gemini-3.5-flash-lite"
    llm_base_url: str = "https://generativelanguage.googleapis.com/v1beta"
    llm_timeout_seconds: float = 10.0

    @classmethod
    def from_env(cls) -> "Settings":
        members = tuple(
            value.strip()
            for value in os.getenv("VERA_TEAM_MEMBERS", "Candidate").split(",")
            if value.strip()
        )
        return cls(
            db_path=os.getenv("VERA_DB_PATH", "data/vera.db"),
            max_actions_per_tick=int(os.getenv("VERA_MAX_ACTIONS_PER_TICK", "5")),
            max_outreach_per_merchant_24h=int(
                os.getenv("VERA_MAX_OUTREACH_PER_MERCHANT_24H", "3")
            ),
            allow_urls=_bool("VERA_ALLOW_URLS", False),
            enable_teardown=_bool("VERA_ENABLE_TEARDOWN", True),
            team_name=os.getenv("VERA_TEAM_NAME", "Vera Decision Agent"),
            team_members=members or ("Candidate",),
            contact_email=os.getenv("VERA_CONTACT_EMAIL", "candidate@example.com"),
            version=os.getenv("VERA_VERSION", "1.0.0"),
            llm_enabled=_bool("VERA_LLM_ENABLED", False),
            llm_provider=os.getenv("VERA_LLM_PROVIDER", "gemini").strip().lower(),
            llm_api_key=os.getenv("VERA_LLM_API_KEY") or os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY", ""),
            llm_model=os.getenv("VERA_LLM_MODEL", "gemini-3.5-flash-lite"),
            llm_base_url=os.getenv(
                "VERA_LLM_BASE_URL", "https://generativelanguage.googleapis.com/v1beta"
            ).rstrip("/"),
            llm_timeout_seconds=float(os.getenv("VERA_LLM_TIMEOUT_SECONDS", "10")),
        )

    def ensure_directories(self) -> None:
        if self.db_path == ":memory:":
            return
        Path(self.db_path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)

