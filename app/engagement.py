from __future__ import annotations

import math
import re
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from app.models import parse_timestamp
from app.policy import language_for, localized, normalize, text_value
from app.store import StateStore, stable_hash


@dataclass(frozen=True)
class EvidenceFact:
    fact_id: str
    scope: str
    version: int
    source_path: str
    subject: str
    predicate: str
    value: str | int | float
    unit: str | None = None
    valid_from: str | None = None
    valid_until: str | None = None
    time_window: str | None = None
    owner: tuple[str, str | None] | None = None
    derived_from: tuple[str, ...] = ()


@dataclass(frozen=True)
class Context:
    trigger_id: str
    trigger: dict
    merchant: dict
    category: dict
    customer: dict | None
    now: datetime
    versions: dict[str, int]

    @property
    def kind(self) -> str:
        return self.trigger["kind"]

    @property
    def payload(self) -> dict:
        return self.trigger.get("payload") or {}

    @property
    def merchant_id(self) -> str:
        return self.merchant["merchant_id"]

    @property
    def customer_id(self) -> str | None:
        return self.customer["customer_id"] if self.customer else None

    @property
    def merchant_name(self) -> str:
        return text_value((self.merchant.get("identity") or {}).get("name"))

    @property
    def addresses(self) -> dict[str, str]:
        addresses = {"trigger": self.trigger_id, "merchant": self.merchant_id, "category": self.merchant["category_slug"]}
        if self.customer_id:
            addresses["customer"] = self.customer_id
        return addresses


@dataclass(frozen=True)
class Plan:
    family: str
    objective: str
    facts: tuple[EvidenceFact, ...]
    claim: str
    cta: str
    slots: tuple[tuple[str, str], ...] = ()
    offer: str = ""
    language: str = "en"
    lever: str = "specificity"

    @property
    def material_hash(self) -> str:
        return stable_hash([self.family, [(f.subject, f.predicate, f.value, f.unit, f.time_window) for f in self.facts], self.slots, self.offer])


FAMILIES = {
    "perf_dip": "recovery", "seasonal_perf_dip": "recovery", "perf_spike": "momentum",
    "research_digest": "research", "regulation_change": "compliance", "cde_opportunity": "research",
    "festival_upcoming": "campaign", "ipl_match_today": "campaign", "active_planning_intent": "campaign",
    "review_theme_emerged": "reviews", "competitor_opened": "positioning", "gbp_unverified": "verification",
    "recall_due": "appointment", "appointment_tomorrow": "appointment", "trial_followup": "appointment",
    "wedding_package_followup": "appointment", "chronic_refill_due": "refill",
    "customer_lapsed_soft": "win_back", "customer_lapsed_hard": "win_back",
    "curious_ask_due": "curiosity", "category_seasonal": "inventory", "supply_alert": "inventory",
    "winback_eligible": "retention", "renewal_due": "retention", "dormant_with_vera": "retention",
    "milestone_reached": "momentum",
}


def audience_name(ctx: Context) -> str:
    identity = (ctx.customer or ctx.merchant).get("identity") or {}
    owner = text_value(identity.get("owner_first_name"), 60) if not ctx.customer else ""
    if owner and ctx.merchant.get("category_slug") == "dentists" and not owner.lower().startswith("dr"):
        return f"Dr. {owner}"
    return owner or text_value(identity.get("name"), 85)


def active_offers(ctx: Context, profile: dict | None = None) -> list[tuple[int, str]]:
    identity = ctx.merchant.get("identity") or {}
    matches = []
    for index, item in enumerate(ctx.merchant.get("offers") or []):
        title = text_value(item.get("title"), 90)
        if not title or item.get("status") != "active":
            continue
        if (profile or {}).get("offer_style") == "premium" and not re.search(r"\b(?:premium|signature)\b", title, re.I):
            continue
        if any(item.get(field) and normalize(str(item[field])) != normalize(str(identity.get(field, ""))) for field in ("city", "locality")):
            continue
        if ctx.customer:
            audience = item.get("audience")
            if audience not in {None, "", "all", "public"}:
                continue
        try:
            if item.get("expires_at") and parse_timestamp(item["expires_at"], allow_date=True) <= ctx.now:
                continue
            if item.get("starts_at") and parse_timestamp(item["starts_at"], allow_date=True) > ctx.now:
                continue
        except (ValueError, TypeError):
            continue
        matches.append((index, title))
    return matches


def appropriate_offer(ctx: Context, topic: str, profile: dict) -> str:
    words = set(re.findall(r"[^\W\d_]+", normalize(topic))) - {"the", "for", "with", "and", "your"}
    options = []
    for _, title in active_offers(ctx, profile):
        matches = len(words & set(re.findall(r"[^\W\d_]+", normalize(title))))
        if matches:
            options.append((-matches, title))
    return min(options)[1] if options else ""


def peer_comparison(ctx: Context) -> tuple[tuple[EvidenceFact, ...], str]:
    peer = ctx.category.get("peer_stats") or {}
    performance = ctx.merchant.get("performance") or {}
    identity = ctx.merchant.get("identity") or {}
    city = text_value(identity.get("city"), 50)
    scope = text_value(peer.get("scope"), 85).replace("_", " ")
    merchant_ctr, peer_ctr = performance.get("ctr"), peer.get("avg_ctr")
    if (not city or not scope or normalize(city) not in normalize(scope)
            or not isinstance(merchant_ctr, (float, int)) or not isinstance(peer_ctr, (float, int))
            or not 0 < merchant_ctr < peer_ctr <= 1):
        return (), ""
    facts = (
        EvidenceFact("merchant_ctr", "merchant", ctx.versions["merchant"], "performance.ctr", "merchant listing", "ctr", merchant_ctr, "ratio"),
        EvidenceFact("peer_ctr", "category", ctx.versions["category"], "peer_stats.avg_ctr", scope, "mean_ctr", peer_ctr, "ratio"),
    )
    return facts, f"Your listing CTR is {percentage(merchant_ctr, ratio=True)}; the supplied average for {scope} is {percentage(peer_ctr, ratio=True)}."


def evidence_date(value: str, now: datetime) -> bool:
    try:
        return parse_timestamp(value, allow_date=True) <= now
    except (TypeError, ValueError):
        return False


def select_digest(ctx: Context) -> dict:
    target = ctx.payload.get("top_item_id") or ctx.payload.get("digest_item_id") or ctx.payload.get("alert_id")
    entries = [entry for entry in ctx.category.get("digest") or []
               if not entry.get("published_at") or evidence_date(entry["published_at"], ctx.now)]
    if target:
        return next((entry for entry in entries if entry.get("id") == target), {})
    terms = set(re.findall(r"\w+", " ".join(ctx.merchant.get("signals") or []).replace("_", " ").casefold()))
    candidates = [entry for entry in entries if entry.get("id") and entry.get("kind") == "research" and entry.get("source")]
    if ctx.kind != "research_digest" or not terms:
        return {}
    def relevance(entry: dict) -> tuple[int, bool, str, str]:
        text = f"{entry.get('patient_segment', '')} {entry.get('title', '')}".replace("_", " ").casefold()
        published = text_value(entry.get("published_at") or entry.get("date"), 35)
        return (len(terms.intersection(re.findall(r"\w+", text))), bool(entry.get("actionable")), published,
                str(entry.get("id", "")))
    selected = max(candidates, key=relevance, default={})
    return selected if selected and relevance(selected)[0] else {}


def valid_slots(ctx: Context) -> tuple[tuple[str, str], ...]:
    values = ctx.payload.get("available_slots") or ctx.payload.get("next_session_options") or []
    slots = []
    for slot in values if isinstance(values, list) else []:
        if not isinstance(slot, dict) or slot.get("available") is False:
            continue
        start = slot.get("iso") or slot.get("start_iso") or slot.get("time_iso") or slot.get("datetime") or slot.get("start")
        try:
            instant = parse_timestamp(start)
            if instant <= ctx.now:
                continue
            local = datetime.fromisoformat(start)
        except (ValueError, TypeError):
            continue
        label = local.isoformat(sep=" ", timespec="minutes")
        entry = (stable_hash((str(slot.get("id", "")), instant.isoformat())), label)
        if entry not in slots:
            slots.append(entry)
    return tuple(slots[:3])


def resolve_context(store: StateStore, trigger_id: str, now: datetime) -> Context | None:
    trigger = store.get_context("trigger", trigger_id)
    if not trigger:
        return None
    payload = trigger["payload"]
    try:
        parse_timestamp(payload["expires_at"])
    except (KeyError, TypeError, ValueError):
        return None
    merchant = store.get_context("merchant", payload.get("merchant_id"))
    if not merchant or not isinstance(payload.get("kind"), str):
        return None
    category = store.get_context("category", merchant["payload"].get("category_slug"))
    if not category:
        return None
    customer = store.get_context("customer", payload.get("customer_id")) if payload.get("scope") == "customer" else None
    if payload.get("scope") == "customer" and not customer:
        return None
    records = {"trigger": trigger, "merchant": merchant, "category": category}
    if customer:
        records["customer"] = customer
    return Context(trigger_id, payload, merchant["payload"], category["payload"], customer["payload"] if customer else None,
                   now, {scope: record["version"] for scope, record in records.items()})


def percentage(value: Any, *, ratio: bool) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return ""
    return f"{abs(value) * (100 if ratio else 1):.4g}%"


def evidence_valid(ctx: Context, fact: EvidenceFact) -> bool:
    if fact.version != ctx.versions.get(fact.scope) or fact.owner != (ctx.merchant_id, ctx.customer_id):
        return False
    for bound, predicate in ((fact.valid_from, lambda date: date <= ctx.now),
                             (fact.valid_until, lambda date: date > ctx.now)):
        if bound and not predicate(parse_timestamp(bound, allow_date=True)):
            return False
    source = getattr(ctx, fact.scope)
    path = fact.source_path
    if fact.predicate == "available_slot_label":
        return fact.scope == "trigger" and (fact.subject, fact.value) in valid_slots(ctx)
    if fact.predicate == "active_offer_title":
        return fact.scope == "merchant" and (int(path.split("[")[1].split("]")[0]), fact.value) in active_offers(ctx)
    digest_match = re.fullmatch(r"digest\[(.+)\]\.(title|source)", path)
    if digest_match:
        item, key = digest_match.groups()
        digest = select_digest(ctx)
        return fact.scope == "category" and item == fact.subject == digest.get("id") and key == fact.predicate and text_value(digest.get(key)) == fact.value
    for part in path.split("."):
        source = source.get(part) if isinstance(source, dict) else None
    if source != fact.value or isinstance(source, bool):
        return False
    if fact.unit in {"count", "days", "km", "ratio"}:
        if not isinstance(source, (float, int)) or not math.isfinite(source) or (fact.unit != "ratio" and source < 0):
            return False
        if fact.unit in {"count", "days"} and int(source) != source:
            return False
    if fact.unit in {"timestamp", "date"}:
        parse_timestamp(source, allow_date=fact.unit == "date")
    if fact.predicate == "relative_change":
        metric = (ctx.payload.get("metric") if fact.scope == "trigger"
                  else path.rsplit(".", 1)[-1].removesuffix("_pct"))
        window = text_value(ctx.payload.get("window"), 35) or None if fact.scope == "trigger" else "the last 7 days"
        baseline, observed = ctx.payload.get("baseline"), ctx.payload.get("observed")
        if fact.scope == "trigger" and (baseline is not None or observed is not None):
            if (not all(isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) for x in (baseline, observed))
                    or baseline <= 0 or observed < 0 or not math.isclose(source, (observed - baseline) / baseline, abs_tol=0.0005)):
                return False
        return fact.unit == "ratio" and source >= -1 and fact.time_window == window and text_value(metric, 42).replace("_", " ") == fact.subject
    return fact.predicate == path.rsplit(".", 1)[-1] or (path, fact.predicate) == ("peer_stats.avg_ctr", "mean_ctr")


def review_topic(value: str) -> str:
    return {"delivery_late": "late deliveries"}.get(value, value.replace("_", " "))


def build_plan(ctx: Context, profile: dict) -> Plan | None:
    kind, data = ctx.kind, ctx.payload
    family = FAMILIES.get(kind, "new_signal")
    delta = data.get("delta_pct")
    structured_performance = (
        family == "new_signal" and not ctx.customer and isinstance(data.get("metric"), str)
        and isinstance(delta, (float, int)) and not isinstance(delta, bool) and math.isfinite(delta) and delta != 0
        and all(key in data for key in ("baseline", "observed", "window"))
    )
    if structured_performance:
        family = "recovery" if delta < 0 else "momentum"
    preferred = (ctx.customer or ctx.merchant).get("identity") or {}
    language = language_for(preferred=profile.get("language") or preferred.get("language_pref") or preferred.get("languages"))
    facts: list[EvidenceFact] = []

    def get(key: str, *, unit: str | None = None, subject: str | None = None) -> str:
        value = data.get(key)
        rendered = text_value(value)
        if rendered:
            facts.append(EvidenceFact(key, "trigger", ctx.versions["trigger"], f"payload.{key}",
                                      subject or kind, key, value, unit, valid_until=ctx.trigger.get("expires_at")))
        return rendered

    claim, offer = "", ""
    lever = "specificity"
    slots = valid_slots(ctx) if family == "appointment" else ()
    cta = "multi_choice_slot" if len(slots) > 1 else "binary_yes_no"
    if structured_performance or kind in {"perf_dip", "seasonal_perf_dip", "perf_spike"}:
        metric, raw, window = data.get("metric"), data.get("delta_pct"), text_value(data.get("window"), 35)
        is_ratio, row_scope, path = True, "trigger", "payload.delta_pct"
        if raw is None and kind in {"perf_dip", "perf_spike"}:
            deltas = (ctx.merchant.get("performance") or {}).get("delta_7d") or {}
            trend = 1 if kind == "perf_spike" else -1
            valid = [(key, v) for key, v in deltas.items() if isinstance(v, (int, float)) and v * trend > 0]
            if valid:
                key, raw = max(valid, key=lambda row: (abs(row[1]), row[0]))
                metric, window = key.removesuffix("_pct"), "the last 7 days"
                row_scope, path = "merchant", f"performance.delta_7d.{key}"
        change = percentage(raw, ratio=is_ratio)
        metric = text_value(metric, 42).replace("_", " ")
        expected_direction = 1 if family == "momentum" else -1
        if metric and change and raw * expected_direction > 0:
            facts.append(EvidenceFact("change", row_scope, ctx.versions[row_scope], path, metric,
                                      "relative_change", raw, "ratio", time_window=window or None))
            direction = "rose" if raw > 0 else "fell"
            claim = localized(language, f"Your {metric} {direction} {change}",
                              f"आपके {metric} में {change} की {'बढ़त' if raw > 0 else 'गिरावट'} है",
                              f"Aapke {metric} {change} {'badhe' if raw > 0 else 'kam hue'} hain")
            if window and language == "en":
                claim += f" over {re.sub(r'^(\d+)d$', r'\1 days', window)}"
            lever = "bounded_loss_framing" if raw < 0 and abs(raw) >= .2 else "practical_assistance"
    elif kind in {"research_digest", "regulation_change", "cde_opportunity"}:
        digest = select_digest(ctx)
        title, source = text_value(digest.get("title")), text_value(digest.get("source"), 85)
        if title and source:
            lever = "knowledge_driven"
            for key, value in (("title", title), ("source", source)):
                facts.append(EvidenceFact(f"digest_{key}", "category", ctx.versions["category"],
                                          f"digest[{digest['id']}].{key}", str(digest["id"]), key, value))
            claim = localized(language, f"{source} reports: {title}", f"{source} की रिपोर्ट: {title}", f"{source} ki report: {title}")
    elif kind == "recall_due":
        last_service = data.get("last_service_date")
        if last_service and not evidence_date(last_service, ctx.now):
            return None
        service, due = get("service_due"), get("due_date", unit="date")
        if service and due:
            service = re.sub(r"^(\d+)_month_", r"\1-month ", service).replace("_", " ")
            lever = "customer_driven"
            claim = localized(language, f"Your {service} follow-up is due on {due}",
                              f"आपका {service} फ़ॉलो-अप {due} को है", f"Aapka {service} follow-up {due} ko due hai")
    elif kind in {"appointment_tomorrow", "trial_followup", "wedding_package_followup"}:
        date = (get("appointment_at", unit="date") or get("appointment_time", unit="date") or get("appointment_date", unit="date")
                or get("trial_date", unit="date") or get("wedding_date", unit="date"))
        label = {"trial_followup": "trial follow-up", "wedding_package_followup": "bridal-prep visit"}.get(kind, "appointment")
        if date:
            claim = localized(language, f"Checking in about your {label} on {date}", f"{date} के आपके {label} के बारे में संदेश", f"{date} wale {label} ke baare mein message")
    elif kind == "chronic_refill_due":
        until = get("stock_runs_out_iso", unit="timestamp")
        if until:
            date = until.split("T")[0]
            claim = localized(language, f"Your refill reminder is for {date}", f"आपका रीफ़िल रिमाइंडर {date} के लिए है", f"Aapka refill reminder {date} ke liye hai")
    elif kind in {"customer_lapsed_soft", "customer_lapsed_hard"}:
        focus, days = get("previous_focus"), get("days_since_last_visit", unit="days")
        if days:
            focus = focus.replace("_", " ") if focus else "your routine"
            claim = localized(language, f"It's been {days} days since your last visit for {focus}",
                              f"आपके पिछले {focus} सत्र को {days} दिन हुए हैं", f"Aapke {focus} wale visit ko {days} din hue hain")
    elif family == "campaign":
        event = get("festival") or get("match") or get("intent_topic")
        when = (get("date", unit="date") or get("match_time_iso", unit="timestamp")).replace("T", " ")
        offer = appropriate_offer(ctx, get("category_relevance") or event, profile)
        if event and (when or kind == "active_planning_intent"):
            lever = "opportunity_framing" if not offer else "practical_assistance"
            if kind == "active_planning_intent":
                topic = event.replace("_", " ")
                claim = localized(language, f"You asked about {topic}", f"आपने {topic} के बारे में पूछा था", f"Aapne {topic} ke baare mein poochha tha")
            else:
                claim = localized(language, f"{event} is scheduled for {when}", f"{event} {when} के लिए तय है", f"{event} {when} ke liye scheduled hai")
    elif family == "reviews":
        theme, occurrences = get("theme"), get("occurrences_30d", unit="count")
        if theme and occurrences:
            lever = "effort_externalization"
            topic = review_topic(theme)
            claim = localized(language, f"{occurrences} reviews in the past 30 days mention {topic}",
                              f"पिछले 30 दिनों की {occurrences} समीक्षाओं में {topic} का ज़िक्र है",
                              f"Pichhle 30 din ke {occurrences} reviews mein {topic} ka zikr hai")
    elif family == "positioning":
        name, distance = get("competitor_name"), get("distance_km", unit="km")
        if name and distance:
            claim = localized(language, f"{name} opened {distance} km away", f"{name} {distance} किमी दूर खुला है", f"{name} {distance} km door khula hai")
    elif family == "verification":
        if data.get("verified") is not True:
            path = get("verification_path")
            if path:
                lever = "effort_externalization"
                step = path.replace("_", " ")
                claim = localized(language, f"Your Google Business Profile verification path is {step}",
                                  f"आपकी Google Business Profile के सत्यापन का तरीका {step} है",
                                  f"Aapki Google Business Profile verification ka tareeka {step} hai")
    elif family == "curiosity":
        if get("ask_template"):
            cta, lever = "open_ended", "curiosity"
            claim = localized(language, "I can turn your latest customer requests into a business post",
                              "ग्राहकों की हाल की माँग पर एक बिज़नेस पोस्ट बना सकती हूँ", "Customers ki recent demand par ek business post bana sakti hoon")
    elif family == "inventory":
        molecule, season = get("molecule"), get("season")
        if molecule:
            claim = localized(language, f"A supplier alert mentions {molecule}", f"आपूर्तिकर्ता की सूचना में {molecule} का ज़िक्र है",
                              f"Supplier alert mein {molecule} ka zikr hai")
        elif season:
            season = season.replace("_", " ")
            claim = localized(language, f"The category update flags {season} inventory planning", f"श्रेणी की सूचना में {season} के स्टॉक की योजना है",
                              f"Category update mein {season} ki inventory planning hai")
    elif family == "retention":
        plan = get("plan")
        remaining, lapse = get("days_remaining", unit="days"), get("days_since_expiry", unit="days")
        idle = get("days_since_last_merchant_message", unit="days")
        if plan and remaining:
            claim = localized(language, f"Your {plan} plan renews in {remaining} days", f"आपके {plan} प्लान का नवीनीकरण {remaining} दिन में है",
                              f"Aapka {plan} plan {remaining} din mein renew hoga")
        elif lapse:
            claim = localized(language, f"Your subscription expired {lapse} days ago", f"आपकी सदस्यता {lapse} दिन पहले समाप्त हुई",
                              f"Aapka subscription {lapse} din pehle khatam hua")
        elif idle:
            claim = localized(language, f"It's been {idle} days since we last worked on your business", f"आपके बिज़नेस पर हमारी पिछली बातचीत को {idle} दिन हुए हैं",
                              f"Aapke business par pichhli baat ko {idle} din hue hain")
    elif kind == "milestone_reached":
        metric, actual, target = get("metric"), get("value_now", unit="count"), get("milestone_value", unit="count")
        if metric and actual and target:
            name = metric.replace("_", " ")
            label = name if name.endswith(" count") else f"{name} count"
            claim = localized(language, f"Your {label} is {actual}, close to {target}",
                              f"आपकी {name} की संख्या {actual} है और {target} के करीब है", f"Aapka {name} count {actual} hai, {target} ke kareeb")
    elif ctx.customer:
        service = get("service") or get("topic")
        when = get("date", unit="date") or get("due_date", unit="date")
        if service and when:
            claim = localized(language, f"A {service} update is scheduled for {when}", f"{service} की जानकारी {when} के लिए है",
                              f"{service} ka update {when} ke liye hai")
    else:
        topic = get("topic") or get("service") or get("event") or get("title")
        when = get("date", unit="date") or get("observed_at", unit="timestamp")
        if topic and when:
            stamp = when.replace("T", " ")
            claim = localized(language, f"Your latest business update flags {topic} for {stamp}",
                              f"आपके बिज़नेस की नई सूचना में {stamp} के लिए {topic} का ज़िक्र है",
                              f"Aapke business update mein {stamp} ke liye {topic} ka zikr hai")

    if not claim or not facts:
        return None
    if offer:
        index = next(index for index, title in active_offers(ctx, profile) if title == offer)
        facts.append(EvidenceFact("active_offer", "merchant", ctx.versions["merchant"], f"offers[{index}].title", ctx.merchant_id,
                                  "active_offer_title", offer))
    for index, (identity, label) in enumerate(slots, 1):
        facts.append(EvidenceFact(f"slot_{index}", "trigger", ctx.versions["trigger"],
                                  "payload.available_slots[] or payload.next_session_options[]", identity,
                                  "available_slot_label", label, valid_until=ctx.trigger.get("expires_at")))
    if family == "recovery" and language == "en" and profile.get("message_length") != "short":
        peer_facts, comparison = peer_comparison(ctx)
        if peer_facts:
            facts.extend(peer_facts)
            claim = f"{claim}. {comparison}"
            lever = "relevant_peer_comparison"
    ownership = (ctx.merchant_id, ctx.customer_id)
    facts = [replace(fact, owner=ownership, fact_id=stable_hash((ctx.addresses[fact.scope], fact.version, fact.fact_id)),
                     derived_from=("payload.baseline", "payload.observed") if fact.source_path == "payload.delta_pct"
                     and ("baseline" in data or "observed" in data) else ()) for fact in facts]
    try:
        if not all(evidence_valid(ctx, fact) for fact in facts):
            return None
    except (ValueError, TypeError, KeyError):
        return None
    return Plan(family, family.replace("_", " "), tuple(facts), claim, cta, slots, offer, language, lever)
