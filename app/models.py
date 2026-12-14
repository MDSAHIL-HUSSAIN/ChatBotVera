from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator, model_validator


def parse_timestamp(value: str, *, allow_date: bool = False) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None and not (allow_date and len(value) == 10):
        raise ValueError("Timestamp must include a time zone")
    return parsed.astimezone(timezone.utc) if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


class FlexibleModel(BaseModel):
    model_config = ConfigDict(extra="allow")


class CategoryVoice(FlexibleModel):
    tone: str | None = None
    vocab_allowed: list[str] = Field(default_factory=list)
    taboos: list[str] = Field(default_factory=list)
    vocab_taboo: list[str] = Field(default_factory=list)


class CategoryPayload(FlexibleModel):
    slug: str = Field(min_length=1)
    voice: CategoryVoice | None = None
    digest: list[dict[str, Any]] = Field(default_factory=list)
    offer_catalog: list[dict[str, Any]] = Field(default_factory=list)
    patient_content_library: list[dict[str, Any]] = Field(default_factory=list)
    peer_stats: dict[str, Any] | None = None


class MerchantPerformance(FlexibleModel):
    window_days: StrictInt | None = None
    ctr: float | None = None
    delta_7d: dict[str, float] | None = None


class Offer(FlexibleModel):
    title: str | None = None
    status: str | None = None


class MerchantPayload(FlexibleModel):
    merchant_id: str = Field(min_length=1)
    category_slug: str = Field(min_length=1)
    identity: dict[str, Any] = Field(default_factory=dict)
    performance: MerchantPerformance | None = None
    offers: list[Offer] = Field(default_factory=list)
    conversation_history: list[dict[str, Any]] = Field(default_factory=list)
    signals: list[str] = Field(default_factory=list)


class Consent(FlexibleModel):
    opted_in_at: str | None = None
    scope: list[str] = Field(default_factory=list)

    @field_validator("opted_in_at")
    @classmethod
    def valid_opt_in(cls, value: str | None) -> str | None:
        if value is not None:
            parse_timestamp(value, allow_date=True)
        return value


class CustomerPayload(FlexibleModel):
    customer_id: str = Field(min_length=1)
    merchant_id: str = Field(min_length=1)
    identity: dict[str, Any] = Field(default_factory=dict)
    preferences: dict[str, Any] = Field(default_factory=dict)
    relationship: dict[str, Any] = Field(default_factory=dict)
    consent: Consent | None = None


class TriggerPayload(FlexibleModel):
    id: str = Field(min_length=1)
    scope: Literal["merchant", "customer"]
    kind: str = Field(min_length=1)
    merchant_id: str = Field(min_length=1)
    customer_id: str | None = Field(default=None, min_length=1)
    payload: dict[str, Any] = Field(default_factory=dict)
    urgency: StrictInt = Field(default=1, ge=1, le=5)
    expires_at: str = Field(min_length=1)

    @model_validator(mode="after")
    def check_destination(self) -> Self:
        if (self.scope == "customer") != bool(self.customer_id):
            raise ValueError("Trigger scope does not match its customer identity")
        parse_timestamp(self.expires_at)
        return self


_CONTEXT_SHAPES = {
    "category": (CategoryPayload, "slug"),
    "merchant": (MerchantPayload, "merchant_id"),
    "customer": (CustomerPayload, "customer_id"),
    "trigger": (TriggerPayload, "id"),
}


class ContextPush(FlexibleModel):
    scope: Literal["category", "merchant", "customer", "trigger"]
    context_id: str = Field(min_length=1, max_length=300)
    version: StrictInt = Field(ge=1)
    payload: dict[str, Any]
    delivered_at: str | None = None

    @model_validator(mode="after")
    def validate_payload(self) -> Self:
        shape, identity = _CONTEXT_SHAPES[self.scope]
        payload = shape.model_validate(self.payload)
        if getattr(payload, identity) != self.context_id:
            raise ValueError("Context identity does not match the payload identity")
        if self.delivered_at is not None:
            parse_timestamp(self.delivered_at)
        return self


class TickRequest(FlexibleModel):
    now: str
    available_triggers: list[str] = Field(default_factory=list, max_length=1000)

    @field_validator("now")
    @classmethod
    def valid_now(cls, value: str) -> str:
        parse_timestamp(value)
        return value


class ReplyRequest(FlexibleModel):
    conversation_id: str = Field(min_length=1, max_length=300)
    merchant_id: str | None = None
    customer_id: str | None = None
    from_role: Literal["merchant", "customer"]
    message: str = Field(min_length=1, max_length=20_000)
    received_at: str
    turn_number: int = Field(ge=1)

    @field_validator("received_at")
    @classmethod
    def valid_received_at(cls, value: str) -> str:
        parse_timestamp(value)
        return value


class ProactiveAction(FlexibleModel):
    conversation_id: str
    merchant_id: str
    customer_id: str | None = None
    send_as: Literal["vera", "merchant_on_behalf"]
    trigger_id: str
    template_name: str
    template_params: list[str]
    body: str
    cta: str
    suppression_key: str
    rationale: str


class TickResponse(BaseModel):
    actions: list[ProactiveAction]


class ReplyResponse(FlexibleModel):
    action: Literal["send", "wait", "end"]
    body: str | None = None
    cta: str | None = None
    wait_seconds: int | None = None
    rationale: str

    @model_validator(mode="after")
    def check_action(self) -> Self:
        if self.action == "send" and not (self.body and self.body.strip()):
            raise ValueError("Send requires a body")
        if self.action == "wait" and not (self.wait_seconds and self.wait_seconds > 0):
            raise ValueError("Wait requires a positive duration")
        return self
