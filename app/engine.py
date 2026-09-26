from __future__ import annotations

import json
import re
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from app.config import Settings
from app.llm import LLMClient, LLMError
from app.models import ProactiveAction, ReplyRequest, ReplyResponse, TickRequest
from app.store import StateStore


URL_RE = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)
NUMBER_RE = re.compile(r"(?<![A-Za-z])(?:₹\s*)?\d[\d,]*(?:\.\d+)?%?")

AUTO_REPLY_PATTERNS = (
    "thank you for contacting",
    "thanks for contacting",
    "our team will respond",
    "we will get back to you",
    "currently unavailable",
    "automated assistant",
    "business hours are",
    "leave a message",
)
STOP_PATTERNS = (
    "stop messaging",
    "do not message",
    "don't message",
    "unsubscribe",
    "remove me",
    "not interested",
    "no more messages",
    "band karo",
)
HOSTILE_PATTERNS = ("spam", "useless", "idiot", "stupid", "harass", "bothering me")
ACCEPT_PATTERNS = (
    "let's do it",
    "lets do it",
    "go ahead",
    "yes please",
    "yes, please",
    "i'm in",
    "i am in",
    "proceed",
    "sounds good",
    "ok do it",
    "okay do it",
    "confirm",
)
NEGATIVE_PATTERNS = ("no thanks", "not now", "maybe later", "not required", "no need")
OFF_TOPIC_PATTERNS = ("gst", "tax filing", "income tax", "loan", "legal case")

CONSENT_BY_TRIGGER = {
    "recall_due": {"recall_reminders", "recall_alerts"},
    "appointment_tomorrow": {"appointment_reminders"},
    "customer_lapsed_soft": {"winback_offers", "promotional_offers"},
    "customer_lapsed_hard": {"winback_offers", "promotional_offers"},
    "trial_followup": {"program_updates", "kids_program_updates", "treatment_followup"},
    "chronic_refill_due": {"refill_reminders"},
    "wedding_package_followup": {"bridal_package_followup"},
}

KINDS_REQUIRING_RICH_TRIGGER = {
    "appointment_tomorrow",
    "competitor_opened",
    "festival_upcoming",
    "milestone_reached",
    "recall_due",
    "regulation_change",
    "research_digest",
    "review_theme_emerged",
    "supply_alert",
    "chronic_refill_due",
}


def parse_datetime(value: str | None, default: datetime | None = None) -> datetime:
    if not value:
        return default or datetime.now(timezone.utc)
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed
    except (ValueError, TypeError):
        return default or datetime.now(timezone.utc)


def first_name(merchant: dict[str, Any]) -> str:
    identity = merchant.get("identity", {})
    owner = str(identity.get("owner_first_name") or "").strip()
    if owner:
        if merchant.get("category_slug") == "dentists" and not owner.lower().startswith("dr"):
            return f"Dr. {owner}"
        return owner
    name = str(identity.get("name") or "there")
    return name.split("'s", 1)[0]


def customer_name(customer: dict[str, Any] | None) -> str:
    return str((customer or {}).get("identity", {}).get("name") or "there")


def active_offers(merchant: dict[str, Any]) -> list[str]:
    return [
        str(offer.get("title"))
        for offer in merchant.get("offers", [])
        if offer.get("status") == "active" and offer.get("title")
    ]


def pct(value: Any) -> str | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if abs(number) <= 1:
        number *= 100
    return f"{abs(number):g}%"


@dataclass
class ResolvedContext:
    trigger_id: str
    trigger: dict[str, Any]
    merchant: dict[str, Any]
    category: dict[str, Any]
    customer: dict[str, Any] | None
    now: datetime
    versions: dict[str, int]


@dataclass
class Candidate:
    context: ResolvedContext
    score: int
    evidence_quality: int
    reasons: list[str] = field(default_factory=list)


@dataclass
class EngagementPlan:
    objective: str
    action: str
    cta: str
    tone: str
    facts: list[str]
    rationale: str


class DecisionEngine:
    def __init__(self, store: StateStore, settings: Settings):
        self.store = store
        self.settings = settings
        self.llm = LLMClient(settings)

    def tick(self, request: TickRequest) -> list[ProactiveAction]:
        now = parse_datetime(request.now)
        candidates: list[Candidate] = []
        seen_ids: set[str] = set()

        for trigger_id in request.available_triggers:
            if trigger_id in seen_ids:
                continue
            seen_ids.add(trigger_id)
            resolved = self._resolve(trigger_id, now)
            if not resolved:
                continue
            candidate = self._eligible_and_score(resolved)
            if candidate:
                candidates.append(candidate)

        # One proactive action per recipient per tick. Stable ordering breaks ties.
        selected: dict[tuple[str, str | None], Candidate] = {}
        for candidate in sorted(
            candidates,
            key=lambda item: (-item.score, item.context.trigger_id),
        ):
            ctx = candidate.context
            key = (str(ctx.trigger.get("merchant_id")), ctx.trigger.get("customer_id"))
            selected.setdefault(key, candidate)

        ranked = sorted(selected.values(), key=lambda item: (-item.score, item.context.trigger_id))
        ranked = ranked[: min(20, self.settings.max_actions_per_tick)]
        if not ranked:
            return []

        # Bound composition concurrency so several model calls still fit the outer deadline.
        completed: dict[int, ProactiveAction] = {}
        with ThreadPoolExecutor(max_workers=min(3, len(ranked))) as pool:
            futures = {pool.submit(self._compose_action, candidate): index for index, candidate in enumerate(ranked)}
            for future in as_completed(futures):
                action = future.result()
                if action:
                    completed[futures[future]] = action
        return [completed[index] for index in sorted(completed)]

    def _resolve(self, trigger_id: str, now: datetime) -> ResolvedContext | None:
        trigger_record = self.store.get_context("trigger", trigger_id)
        if not trigger_record:
            return None
        trigger = trigger_record["payload"]
        merchant_id = trigger.get("merchant_id") or trigger.get("payload", {}).get("merchant_id")
        merchant_record = self.store.get_context("merchant", merchant_id)
        if not merchant_record:
            return None
        merchant = merchant_record["payload"]
        category_record = self.store.get_context("category", merchant.get("category_slug"))
        if not category_record:
            return None

        customer_record = None
        customer = None
        customer_id = trigger.get("customer_id") or trigger.get("payload", {}).get("customer_id")
        if trigger.get("scope") == "customer":
            customer_record = self.store.get_context("customer", customer_id)
            if not customer_record:
                return None
            customer = customer_record["payload"]

        return ResolvedContext(
            trigger_id=trigger_id,
            trigger=trigger,
            merchant=merchant,
            category=category_record["payload"],
            customer=customer,
            now=now,
            versions={
                "trigger": trigger_record["version"],
                "merchant": merchant_record["version"],
                "category": category_record["version"],
                "customer": customer_record["version"] if customer_record else 0,
            },
        )

    def _eligible_and_score(self, ctx: ResolvedContext) -> Candidate | None:
        trigger = ctx.trigger
        merchant_id = str(trigger.get("merchant_id") or "")
        customer_id = trigger.get("customer_id")
        kind = str(trigger.get("kind") or "unknown")
        payload = trigger.get("payload") or {}
        suppression_key = str(trigger.get("suppression_key") or f"trigger:{ctx.trigger_id}")

        if not merchant_id or merchant_id != ctx.merchant.get("merchant_id"):
            return None
        if self.store.merchant_opted_out(merchant_id, ctx.now):
            return None
        if self.store.suppression_active(suppression_key, ctx.now):
            return None
        expires_at = parse_datetime(trigger.get("expires_at"), datetime.max.replace(tzinfo=timezone.utc))
        if expires_at <= ctx.now:
            return None
        if self.store.outreach_count(merchant_id, ctx.now) >= self.settings.max_outreach_per_merchant_24h:
            return None

        if trigger.get("scope") == "customer":
            customer = ctx.customer or {}
            if customer.get("merchant_id") != merchant_id:
                return None
            preferences = customer.get("preferences") or {}
            if preferences.get("reminder_opt_in") is False or preferences.get("channel") in {"none", "none_recorded"}:
                return None
            consent = set((customer.get("consent") or {}).get("scope") or [])
            allowed_scopes = CONSENT_BY_TRIGGER.get(kind)
            if allowed_scopes and not consent.intersection(allowed_scopes):
                return None
            if not (customer.get("consent") or {}).get("opted_in_at"):
                return None

        placeholder = bool(payload.get("placeholder"))
        if placeholder and kind in KINDS_REQUIRING_RICH_TRIGGER:
            return None
        if placeholder and kind in {"perf_dip", "perf_spike"}:
            deltas = (ctx.merchant.get("performance") or {}).get("delta_7d") or {}
            values = [value for value in deltas.values() if isinstance(value, (int, float))]
            if kind == "perf_dip" and not any(value < 0 for value in values):
                return None
            if kind == "perf_spike" and not any(value > 0 for value in values):
                return None
        if placeholder and kind == "dormant_with_vera":
            return None

        urgency = max(1, min(5, int(trigger.get("urgency") or 1)))
        evidence_quality = 1 if placeholder else (3 if len(payload) >= 2 else 2)
        score = urgency * 20 + evidence_quality * 8
        if trigger.get("scope") == "customer":
            score += 8
        if kind in {"regulation_change", "supply_alert", "renewal_due", "appointment_tomorrow"}:
            score += 12
        if kind in {"curious_ask_due", "dormant_with_vera"}:
            score -= 8
        return Candidate(ctx, score, evidence_quality, [f"urgency={urgency}", f"evidence={evidence_quality}"])

    def _compose_action(self, candidate: Candidate) -> ProactiveAction | None:
        ctx = candidate.context
        plan = self._plan(ctx)
        if not plan.facts:
            return None

        body = self._llm_body(ctx, plan) or self._fallback_body(ctx, plan)
        violations = self._validate_body(body, ctx, plan)
        if violations:
            body = self._fallback_body(ctx, plan)
            violations = self._validate_body(body, ctx, plan)
            if violations:
                return None

        merchant_id = str(ctx.trigger.get("merchant_id"))
        customer_id = ctx.trigger.get("customer_id")
        conv_id = f"conv_{uuid.uuid4().hex[:16]}"
        kind = str(ctx.trigger.get("kind") or "generic")
        suppression_key = str(ctx.trigger.get("suppression_key") or f"trigger:{ctx.trigger_id}")
        recipient = customer_name(ctx.customer) if customer_id else first_name(ctx.merchant)
        template_name = f"{'merchant' if customer_id else 'vera'}_{re.sub(r'[^a-z0-9_]+', '_', kind.lower())}_v1"
        rationale = (
            f"Selected {kind} as the highest-ranked eligible signal; "
            f"used grounded context only; objective={plan.objective}."
        )
        action = ProactiveAction(
            conversation_id=conv_id,
            merchant_id=merchant_id,
            customer_id=customer_id,
            send_as="merchant_on_behalf" if customer_id else "vera",
            trigger_id=ctx.trigger_id,
            template_name=template_name,
            template_params=[recipient, plan.objective, body],
            body=body,
            cta=plan.cta,
            suppression_key=suppression_key,
            rationale=rationale,
        )
        self.store.create_conversation(
            conv_id, merchant_id, customer_id, ctx.trigger_id, plan.objective, body
        )
        self.store.add_turn(conv_id, merchant_id, "vera_proactive", body, ctx.now.isoformat())
        self.store.suppress(
            suppression_key,
            merchant_id,
            customer_id,
            "proactive_message_sent",
            ctx.trigger.get("expires_at"),
        )
        return action

    def _find_digest(self, ctx: ResolvedContext) -> dict[str, Any] | None:
        payload = ctx.trigger.get("payload") or {}
        target = payload.get("top_item_id") or payload.get("digest_item_id") or payload.get("alert_id")
        if not target:
            return None
        for item in ctx.category.get("digest", []):
            if item.get("id") == target:
                return item
        return None

    def _plan(self, ctx: ResolvedContext) -> EngagementPlan:
        trigger = ctx.trigger
        kind = str(trigger.get("kind") or "unknown")
        payload = trigger.get("payload") or {}
        merchant = ctx.merchant
        category = ctx.category
        facts: list[str] = []
        objective = kind
        action = "offer one useful next step"
        cta = "binary_yes_no"

        digest = self._find_digest(ctx)
        if digest:
            facts.extend(str(digest.get(key)) for key in ("title", "source", "summary") if digest.get(key))
        offers = active_offers(merchant)

        if kind in {"research_digest", "cde_opportunity", "regulation_change", "supply_alert"}:
            objective = "share a relevant, source-backed update"
            action = "offer to prepare the practical follow-up"
        elif kind in {"perf_dip", "seasonal_perf_dip"}:
            objective = "respond to a performance decline"
            metric = payload.get("metric")
            raw_change = payload.get("delta_pct")
            if raw_change is None:
                deltas = (merchant.get("performance") or {}).get("delta_7d") or {}
                matching = [(name.removesuffix("_pct"), value) for name, value in deltas.items() if isinstance(value, (int, float)) and value < 0]
                if matching:
                    metric, raw_change = matching[0]
            change = pct(raw_change)
            if metric and change:
                facts.append(f"{metric} changed down by {change} over {payload.get('window', 'the stated window')}")
            action = "offer one recovery action"
        elif kind == "perf_spike":
            objective = "reinforce recent performance growth"
            metric = payload.get("metric")
            raw_change = payload.get("delta_pct")
            if raw_change is None:
                deltas = (merchant.get("performance") or {}).get("delta_7d") or {}
                matching = [(name.removesuffix("_pct"), value) for name, value in deltas.items() if isinstance(value, (int, float)) and value > 0]
                if matching:
                    metric, raw_change = matching[0]
            change = pct(raw_change)
            if metric and change:
                facts.append(f"{metric} increased by {change} over {payload.get('window', 'the stated window')}")
            if payload.get("likely_driver"):
                facts.append(f"likely driver supplied: {payload['likely_driver']}")
        elif kind == "renewal_due":
            objective = "help the merchant handle an upcoming renewal"
            facts.append(f"renewal is due in {payload.get('days_remaining')} days")
            if payload.get("renewal_amount") is not None:
                facts.append(f"renewal amount is ₹{payload['renewal_amount']}")
        elif kind in {"recall_due", "appointment_tomorrow", "trial_followup"}:
            objective = "make the next booking step easy"
            cta = "multi_choice_slot" if payload.get("available_slots") or payload.get("next_session_options") else "binary_yes_no"
            for key in ("service_due", "last_service_date", "due_date", "trial_date"):
                if payload.get(key):
                    facts.append(f"{key}: {payload[key]}")
            for slot in payload.get("available_slots", []) + payload.get("next_session_options", []):
                if slot.get("label"):
                    facts.append(f"available slot: {slot['label']}")
        elif kind in {"customer_lapsed_soft", "customer_lapsed_hard"}:
            objective = "invite a lapsed customer back without pressure"
            if payload.get("days_since_last_visit"):
                facts.append(f"last visit was {payload['days_since_last_visit']} days ago")
            if payload.get("previous_focus"):
                facts.append(f"previous focus: {payload['previous_focus']}")
        elif kind == "chronic_refill_due":
            objective = "confirm a consented medicine refill"
            if payload.get("molecule_list"):
                facts.append("medicines: " + ", ".join(map(str, payload["molecule_list"])))
            if payload.get("stock_runs_out_iso"):
                facts.append(f"expected run-out: {payload['stock_runs_out_iso']}")
        elif kind == "wedding_package_followup":
            objective = "continue the consented bridal follow-up"
            for key in ("wedding_date", "trial_completed", "days_to_wedding"):
                if payload.get(key) is not None:
                    facts.append(f"{key}: {payload[key]}")
        elif kind == "festival_upcoming":
            objective = "prepare a timely festival campaign"
            facts.append(f"{payload.get('festival')} is on {payload.get('date')}")
        elif kind == "review_theme_emerged":
            objective = "address a repeated review theme"
            facts.append(f"{payload.get('occurrences_30d')} recent reviews mention {payload.get('theme')}")
        elif kind == "milestone_reached":
            objective = "convert an imminent milestone into action"
            facts.append(f"{payload.get('metric')} is {payload.get('value_now')}, near {payload.get('milestone_value')}")
        elif kind == "competitor_opened":
            objective = "respond calmly to a nearby competitor"
            facts.append(
                f"{payload.get('competitor_name')} opened {payload.get('distance_km')} km away on {payload.get('opened_date')}"
            )
        elif kind == "gbp_unverified":
            objective = "complete Google Business Profile verification"
            facts.append(f"verification path: {payload.get('verification_path')}")
        elif kind == "ipl_match_today":
            objective = "prepare for today's match demand"
            facts.append(f"{payload.get('match')} at {payload.get('venue')} starts {payload.get('match_time_iso')}")
        elif kind == "category_seasonal":
            objective = "adjust inventory for the supplied seasonal trend"
            facts.extend(map(str, payload.get("trends", [])))
        elif kind == "active_planning_intent":
            objective = "move the merchant's expressed idea into a draft"
            if payload.get("intent_topic"):
                facts.append(f"merchant asked about {payload['intent_topic']}")
            if payload.get("merchant_last_message"):
                facts.append(f"merchant said: {payload['merchant_last_message']}")
        elif kind == "curious_ask_due":
            objective = "learn current customer demand and turn it into content"
            facts.append(f"ask topic: {payload.get('ask_template', 'current customer demand')}")
            cta = "open_ended"
        elif kind in {"dormant_with_vera", "winback_eligible"}:
            objective = "restart a useful merchant conversation"
            if payload.get("days_since_last_merchant_message"):
                facts.append(f"last merchant message was {payload['days_since_last_merchant_message']} days ago")
            if payload.get("days_since_expiry"):
                facts.append(f"subscription expired {payload['days_since_expiry']} days ago")
        else:
            facts.extend(f"{key}: {value}" for key, value in payload.items() if key != "placeholder" and value is not None)

        if offers and kind not in {"research_digest", "regulation_change", "supply_alert"}:
            facts.append(f"active offer: {offers[0]}")
        if not facts and payload.get("placeholder"):
            performance = merchant.get("performance") or {}
            delta = (performance.get("delta_7d") or {}).get("calls_pct")
            if kind in {"perf_dip", "perf_spike"} and delta is not None:
                facts.append(f"merchant calls 7-day change: {pct(delta)}")

        tone = str((category.get("voice") or {}).get("tone") or "concise_advisory")
        return EngagementPlan(objective, action, cta, tone, facts[:5], f"kind={kind}; evidence={len(facts)}")

    def _llm_body(self, ctx: ResolvedContext, plan: EngagementPlan) -> str | None:
        if not self.llm.available:
            return None
        system = (
            "You compose one concise WhatsApp message for Vera. Return strict JSON with one key: body. "
            "Use only the supplied facts. Never invent a number, date, price, offer, source, competitor, "
            "capacity, URL, or completed action. Use one primary CTA and no markdown."
        )
        user = json.dumps(
            {
                "audience": "customer" if ctx.customer else "merchant",
                "merchant": ctx.merchant.get("identity", {}),
                "customer": (ctx.customer or {}).get("identity", {}),
                "language_preference": (ctx.customer or {}).get("identity", {}).get("language_pref")
                or ctx.merchant.get("identity", {}).get("languages", ["en"]),
                "tone": plan.tone,
                "objective": plan.objective,
                "recommended_action": plan.action,
                "cta": plan.cta,
                "allowed_facts": plan.facts,
            },
            ensure_ascii=False,
        )
        try:
            result = self.llm.generate_json(system, user)
            body = result.get("body")
            return str(body).strip() if body else None
        except LLMError:
            return None

    def _fallback_body(self, ctx: ResolvedContext, plan: EngagementPlan) -> str:
        kind = str(ctx.trigger.get("kind") or "")
        payload = ctx.trigger.get("payload") or {}
        merchant = ctx.merchant
        customer = ctx.customer
        name = customer_name(customer) if customer else first_name(merchant)
        offer = active_offers(merchant)

        if customer:
            merchant_name = str(merchant.get("identity", {}).get("name") or "the merchant")
            if kind == "recall_due":
                slots = [s.get("label") for s in payload.get("available_slots", []) if s.get("label")]
                slot_text = " or ".join(slots[:2])
                offer_text = f" {offer[0]} is active." if offer else ""
                return f"Hi {name}, {merchant_name} here. Your {payload.get('service_due', 'recall')} is due on {payload.get('due_date')}.{offer_text} {('Available: ' + slot_text + '. ') if slot_text else ''}Would you like us to book it?"
            if kind == "trial_followup":
                slots = [s.get("label") for s in payload.get("next_session_options", []) if s.get("label")]
                when = f" The next available session is {slots[0]}." if slots else ""
                return f"Hi {name}, {merchant_name} here. Following up on your trial from {payload.get('trial_date')}.{when} Would you like us to reserve a place?"
            if kind == "chronic_refill_due":
                medicines = ", ".join(map(str, payload.get("molecule_list", [])))
                return f"Namaste {name}, {merchant_name} here. Your refill for {medicines} is expected to run out on {str(payload.get('stock_runs_out_iso')).split('T')[0]}. Reply CONFIRM if you want us to prepare the same refill; tell us if the prescription changed."
            if kind == "wedding_package_followup":
                return f"Hi {name}, {merchant_name} here. Your wedding is on {payload.get('wedding_date')}, and your trial was on {payload.get('trial_completed')}. Would you like us to plan the next bridal-prep step?"
            if kind in {"customer_lapsed_soft", "customer_lapsed_hard"}:
                days = payload.get("days_since_last_visit")
                timing = f" It has been {days} days since your last visit." if days else ""
                return f"Hi {name}, {merchant_name} here.{timing} No pressure—we wanted to check whether you'd like help restarting your {payload.get('previous_focus', 'routine')}. Want us to suggest one suitable next step?"

        prefix = name
        digest = self._find_digest(ctx)
        if kind in {"research_digest", "regulation_change", "cde_opportunity", "supply_alert"} and digest:
            title = digest.get("title")
            source = digest.get("source")
            return f"{prefix}, a relevant update just landed: {title}. Source: {source}. Want me to turn this into the practical next step for your business?"
        if kind == "supply_alert":
            batches = ", ".join(map(str, payload.get("affected_batches", [])))
            return f"{prefix}, urgent supply alert for {payload.get('molecule')}: batches {batches} from {payload.get('manufacturer')} are affected. Want me to draft a customer notification and replacement checklist?"
        if kind in {"perf_dip", "seasonal_perf_dip"}:
            raw_change = payload.get("delta_pct")
            metric = payload.get("metric")
            if raw_change is None:
                deltas = (merchant.get("performance") or {}).get("delta_7d") or {}
                matching = [(key.removesuffix("_pct"), value) for key, value in deltas.items() if isinstance(value, (int, float)) and value < 0]
                if matching:
                    metric, raw_change = matching[0]
            change = pct(raw_change)
            metric = metric or "performance"
            seasonal = " The trigger marks this as an expected seasonal change." if payload.get("is_expected_seasonal") else ""
            return f"{prefix}, your {metric} is down {change} over {payload.get('window', 'the latest period')}.{seasonal} Want me to draft one focused recovery action?"
        if kind == "perf_spike":
            raw_change = payload.get("delta_pct")
            metric = payload.get("metric")
            if raw_change is None:
                deltas = (merchant.get("performance") or {}).get("delta_7d") or {}
                matching = [(key.removesuffix("_pct"), value) for key, value in deltas.items() if isinstance(value, (int, float)) and value > 0]
                if matching:
                    metric, raw_change = matching[0]
            return f"{prefix}, your {metric or 'performance'} is up {pct(raw_change)} over {payload.get('window', 'the latest period')}. Want me to draft a quick follow-up that builds on this momentum?"
        if kind == "renewal_due":
            return f"{prefix}, your {payload.get('plan')} plan renews in {payload.get('days_remaining')} days for ₹{payload.get('renewal_amount')}. Want me to help you review the renewal next step?"
        if kind == "festival_upcoming":
            offer_text = f" Your active {offer[0]} gives us something real to use." if offer else ""
            return f"{prefix}, {payload.get('festival')} is on {payload.get('date')}.{offer_text} Want me to draft one category-relevant campaign?"
        if kind == "review_theme_emerged":
            return f"{prefix}, {payload.get('occurrences_30d')} recent reviews mention {str(payload.get('theme')).replace('_', ' ')}. Want me to draft one practical response and an operational fix?"
        if kind == "milestone_reached":
            return f"{prefix}, your {str(payload.get('metric')).replace('_', ' ')} is at {payload.get('value_now')}, close to {payload.get('milestone_value')}. Want me to draft a small push to cross it?"
        if kind == "competitor_opened":
            return f"{prefix}, {payload.get('competitor_name')} opened {payload.get('distance_km')} km away on {payload.get('opened_date')}. Want me to compare one grounded positioning response using your current profile?"
        if kind == "gbp_unverified":
            return f"{prefix}, your Google Business Profile is still unverified. The supplied verification path is {str(payload.get('verification_path')).replace('_', ' ')}. Want the exact verification checklist?"
        if kind == "ipl_match_today":
            return f"{prefix}, {payload.get('match')} starts at {str(payload.get('match_time_iso')).split('T')[-1][:5]} today at {payload.get('venue')}. Want me to draft one match-day message around your active offer?"
        if kind == "category_seasonal":
            trends = ", ".join(map(str, payload.get("trends", [])[:3])).replace("_", " ")
            return f"{prefix}, the supplied seasonal signals show {trends}. Want me to turn these into a simple stock-priority checklist?"
        if kind == "active_planning_intent":
            topic = str(payload.get("intent_topic", "your idea")).replace("_", " ")
            return f"{prefix}, you asked what a {topic} could look like. I can draft a starter version using only your current business details—shall I prepare it now?"
        if kind == "curious_ask_due":
            return f"{prefix}, quick check: what service has customers asked for most this week? I'll turn your answer into a short Google post and WhatsApp reply."
        if kind == "dormant_with_vera":
            return f"{prefix}, it has been {payload.get('days_since_last_merchant_message')} days since our last conversation about {str(payload.get('last_topic')).replace('_', ' ')}. Is that still the most useful thing to work on?"
        if kind == "winback_eligible":
            return f"{prefix}, your subscription expired {payload.get('days_since_expiry')} days ago and the supplied performance change is {pct(payload.get('perf_dip_pct'))} down. Want me to show one concrete recovery option before discussing renewal?"

        fact = plan.facts[0] if plan.facts else "a new signal is available"
        return f"{prefix}, {fact}. Want me to prepare the next useful step?"

    def _validate_body(self, body: str, ctx: ResolvedContext, plan: EngagementPlan) -> list[str]:
        violations: list[str] = []
        if not body or not body.strip():
            return ["empty_body"]
        if len(body) > 1200:
            violations.append("excessive_length")
        if URL_RE.search(body) and not self.settings.allow_urls:
            violations.append("url_forbidden")
        lower = body.lower()
        taboos = (ctx.category.get("voice") or {}).get("vocab_taboo") or []
        for taboo in taboos:
            normalized = str(taboo).lower().split("(", 1)[0].strip()
            if normalized and normalized in lower:
                violations.append(f"taboo:{normalized}")
        if "trigger_id" in lower or "suppression_key" in lower:
            violations.append("internal_jargon")
        if body.count("?") > 2:
            violations.append("multiple_ctas")
        allowed_source = json.dumps(
            {
                "trigger": ctx.trigger,
                "merchant": ctx.merchant,
                "category": ctx.category,
                "customer": ctx.customer,
                "derived_facts": plan.facts,
            },
            ensure_ascii=False,
            default=str,
        )
        allowed_numbers = {self._normalize_number(token) for token in NUMBER_RE.findall(allowed_source)}
        for token in NUMBER_RE.findall(body):
            if self._normalize_number(token) not in allowed_numbers:
                violations.append(f"unsupported_number:{token}")
        return violations

    @staticmethod
    def _normalize_number(value: str) -> str:
        return value.replace("₹", "").replace(",", "").replace("%", "").strip().lstrip("0") or "0"


class ConversationEngine:
    def __init__(self, store: StateStore):
        self.store = store

    def reply(self, request: ReplyRequest) -> ReplyResponse:
        now = parse_datetime(request.received_at)
        conv = self.store.get_conversation(request.conversation_id)
        if not conv:
            self.store.create_conversation(
                request.conversation_id,
                request.merchant_id,
                request.customer_id,
                None,
                "continue the current engagement",
            )
            conv = self.store.get_conversation(request.conversation_id) or {}
        if conv.get("ended"):
            return ReplyResponse(action="end", rationale="Conversation is already closed.")

        merchant_id = request.merchant_id or conv.get("merchant_id")
        self.store.add_turn(
            request.conversation_id,
            merchant_id,
            request.from_role,
            request.message,
            now.isoformat(),
        )
        text = " ".join(request.message.lower().split())

        if any(pattern in text for pattern in STOP_PATTERNS):
            if merchant_id:
                until = (now + timedelta(days=30)).isoformat()
                self.store.suppress(
                    f"merchant_optout:{merchant_id}", merchant_id, request.customer_id, "explicit_opt_out", until
                )
            self.store.update_conversation(request.conversation_id, state="ended", ended=True)
            return ReplyResponse(action="end", rationale="Explicit stop or opt-out request; conversation closed.")

        if any(pattern in text for pattern in AUTO_REPLY_PATTERNS):
            count = self.store.repeated_inbound_count(merchant_id, request.message)
            if count >= 3:
                self.store.update_conversation(request.conversation_id, state="ended", ended=True)
                return ReplyResponse(action="end", rationale="Repeated canned auto-reply detected; closing to avoid a loop.")
            wait_seconds = 14_400 if count == 1 else 86_400
            self.store.update_conversation(request.conversation_id, state="waiting")
            return ReplyResponse(
                action="wait",
                wait_seconds=wait_seconds,
                rationale=f"Canned auto-reply detected ({count} occurrence); backing off.",
            )

        if any(pattern in text for pattern in HOSTILE_PATTERNS):
            self.store.update_conversation(request.conversation_id, state="ended", ended=True)
            return ReplyResponse(action="end", rationale="Hostile response detected; ending without further persuasion.")

        if any(pattern in text for pattern in OFF_TOPIC_PATTERNS):
            body = "That is outside what I can help with directly; a qualified CA or specialist is the right person. I can still help with the business engagement we were discussing."
            return self._send(request, merchant_id, body, "none", "Declined an out-of-scope request and stayed on mission.")

        if any(pattern in text for pattern in ACCEPT_PATTERNS):
            body = "Great—moving to action. I’ll prepare the agreed draft using the details already shared. Reply CONFIRM to approve the draft before anything is sent or published."
            self.store.update_conversation(request.conversation_id, state="execution")
            return self._send(request, merchant_id, body, "binary_confirm_cancel", "Explicit commitment detected; transitioned from persuasion to execution.")

        if any(pattern in text for pattern in NEGATIVE_PATTERNS):
            self.store.update_conversation(request.conversation_id, state="ended", ended=True)
            return ReplyResponse(action="end", rationale="Recipient declined; ending gracefully.")

        if "?" in request.message or text.startswith(("what", "how", "why", "when", "price", "kitna")):
            body = "Happy to clarify. I’ll keep the answer limited to the facts already shared in this conversation—what specific detail would you like confirmed?"
            return self._send(request, merchant_id, body, "open_ended", "Recipient asked a question; requested the exact detail without inventing information.")

        body = "Got it. Would you like me to prepare the concrete next step from this conversation now?"
        return self._send(request, merchant_id, body, "binary_yes_no", "Acknowledged an unclear reply and offered one low-friction next step.")

    def _send(
        self,
        request: ReplyRequest,
        merchant_id: str | None,
        body: str,
        cta: str,
        rationale: str,
    ) -> ReplyResponse:
        if self.store.body_seen_in_conversation(request.conversation_id, body):
            self.store.update_conversation(request.conversation_id, state="ended", ended=True)
            return ReplyResponse(action="end", rationale="Equivalent response already sent; ending to avoid repetition.")
        self.store.add_turn(request.conversation_id, merchant_id, "vera", body)
        self.store.update_conversation(request.conversation_id, last_outbound=body)
        return ReplyResponse(action="send", body=body, cta=cta, rationale=rationale)

