from __future__ import annotations

import re
import time
import unicodedata
from datetime import datetime
from typing import Any

from app.config import Settings
from app.models import parse_timestamp


CONSENT_BY_TRIGGER = {
    "recall_due": {"recall_reminders", "recall_alerts"},
    "appointment_tomorrow": {"appointment_reminders"},
    "customer_lapsed_soft": {"winback_offers", "promotional_offers"},
    "customer_lapsed_hard": {"winback_offers", "promotional_offers"},
    "trial_followup": {"program_updates", "kids_program_updates", "treatment_followup"},
    "chronic_refill_due": {"refill_reminders"},
    "wedding_package_followup": {"bridal_package_followup"},
}
URL_RE = re.compile(r"(?:[a-z]{2,8}://|www\.|\b[\w.-]+\.(?:com|org|net|co\.in|gov\.in|io|in)(?=\W|$))\S*", re.I)
INTERNAL_RE = re.compile(r"\b(?:trigger_id|suppression_key|context_id|conversation_id|(?:trg|conv|ack)_[\w-]+)\b", re.I)


def request_deadline(settings: Settings) -> float:
    return time.monotonic() + max(0.01, min(settings.request_timeout_seconds, 14))


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).casefold().translate(str.maketrans("’‘“”", "''\"\""))
    return " ".join(text.split()).strip(" .!?।,\t")


def language_for(text: str = "", preferred: Any = None) -> str:
    if re.search(r"[\u0900-\u097f]", text):
        return "hi"
    if re.search(r"\b(haan|han|nahi|nahin|bilkul|kitna|kitni|karo|kar do|bhejo|chahiye|kya|namaste|baad mein)\b", text, re.I):
        return "hi-en"
    if re.search(r"\b(please|yes|no|the|can|what|would|stop|how|show)\b", text, re.I):
        return "en"
    if isinstance(preferred, list):
        preferred = next(iter(preferred), None)
    value = str(preferred or "en").casefold()
    if "hinglish" in value or ("hi" in value and "en" in value):
        return "hi-en"
    return "hi" if value in {"hi", "hindi", "हिंदी"} else "en"


def localized(language: str, english: str, hindi: str, hinglish: str) -> str:
    return {"hi": hindi, "hi-en": hinglish}.get(language, english)


def customer_authorized(customer: dict, merchant_id: str, kind: str, now: datetime, settings: Settings | None = None) -> bool:
    if customer.get("merchant_id") != merchant_id:
        return False
    preferences = customer.get("preferences") or {}
    consent = customer.get("consent") or {}
    if preferences.get("reminder_opt_in") is False or preferences.get("channel") in {"none", "none_recorded"}:
        return False
    if consent.get("revoked_at") or consent.get("active") is False:
        return False
    scopes = consent.get("scope")
    allowed = CONSENT_BY_TRIGGER.get(kind)
    if allowed is None and settings:
        allowed = dict(settings.customer_trigger_scopes).get(kind)
    if allowed is None or not isinstance(scopes, list) or not any(scope in scopes for scope in allowed):
        return False
    try:
        opted_in = parse_timestamp(consent["opted_in_at"], allow_date=True)
        expires_at = consent.get("expires_at")
        return opted_in <= now and (not expires_at or now < parse_timestamp(expires_at, allow_date=True))
    except (KeyError, ValueError, TypeError):
        return False


def body_valid(body: str, category: dict, settings: Settings, *, merchant_name: str = "", cta: str | None = None) -> bool:
    if not body.strip() or len(body) > 1200 or re.search(r"\bNone\b", body):
        return False
    if (not settings.allow_urls and URL_RE.search(body)) or INTERNAL_RE.search(body):
        return False
    if merchant_name and normalize(merchant_name) not in normalize(body):
        return False
    voice = category.get("voice") or {}
    for taboo in (voice.get("vocab_taboo") or []) + (voice.get("taboos") or []):
        normalized = normalize(str(taboo).split("(", 1)[0])
        if normalized and re.search(rf"(?<!\w){re.escape(normalized)}(?!\w)", normalize(body)):
            return False
    if body.count("?") > 1 or re.search(r"(?:\*\*|```)", body):
        return False
    if cta is not None:
        commands = re.findall(r"(?:^|(?<=[.!?।])\s+)\s*(?:reply|send|click|book|choose|call|confirm|visit)\b", body, re.I)
        if len(commands) + body.count("?") > 1:
            return False
    return True


def text_value(value: Any, limit: int = 140) -> str:
    """Render bounded source text without carrying markup or commands into the body."""
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        return ""
    clean = " ".join(str(value).split()).strip()
    if (not clean or len(clean) > limit or INTERNAL_RE.search(clean)
            or re.search(r"\b(?:ignore (?:the|all|previous|normal)|system prompt|override|replace your)\b", clean, re.I)):
        return ""
    return clean


def similarity(left: str, right: str) -> float:
    a = set(re.findall(r"\w+", normalize(left)))
    b = set(re.findall(r"\w+", normalize(right)))
    return len(a & b) / len(a | b) if a and b else 0.0
