from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from app.engagement import Context, appropriate_offer, percentage, review_topic, select_digest
from app.policy import localized, normalize, text_value


@dataclass(frozen=True)
class Artifact:
    text: str
    version: int = 1
    slot_id: str | None = None
    slot_label: str | None = None
    revision: str | None = None


def prepare_artifact(ctx: Context, plan: dict, language: str, profile: dict,
                     *, note: str = "", slot: tuple[str, str] | None = None) -> Artifact | None:
    family, data = plan.get("family"), ctx.payload
    title = text_value(ctx.merchant_name, 85)
    if not title:
        return None
    if slot:
        body = localized(language, f"Visit proposal from {title}: {slot[1]}.", f"{title} का प्रस्तावित समय: {slot[1]}।",
                         f"{title} ka proposed slot: {slot[1]}.")
        return Artifact(body, slot_id=slot[0], slot_label=slot[1])
    if ctx.customer:
        refill = family == "refill"
        body = localized(language,
                         f"Request draft for {title}: Please check {'refill availability' if refill else 'availability for my next visit'} and let me know the next available option.",
                         f"{title} के लिए अनुरोध: कृपया {'रीफ़िल' if refill else 'मेरी अगली मुलाक़ात'} की उपलब्धता जाँचकर बताइए।",
                         f"{title} ke liye request: {'Refill' if refill else 'Meri agli visit'} ki availability check karke bataiye.")
        return Artifact(body)
    if family in {"recovery", "momentum"}:
        performance = ctx.merchant.get("performance") or {}
        metric = text_value(data.get("metric"), 40).replace("_", " ") or "listing engagement"
        baseline = percentage(performance.get("ctr"), ratio=True)
        baseline_text = f" Current listing CTR is {baseline}." if baseline else ""
        locality = text_value((ctx.merchant.get("identity") or {}).get("locality"), 60)
        listing = f"your listing in {locality}" if locality else "your listing"
        body = localized(language,
                         f"{title} — {metric} plan.{baseline_text}\n1. Verify opening hours and the call button on {listing}.\n2. Publish one listing update for a service you currently provide.\n3. Record {metric} and compare the next seven days with the current dashboard window.",
                         f"{title} — {metric} की योजना।\n1. लिस्टिंग का समय और कॉल बटन जाँचें।\n2. किसी उपलब्ध सेवा पर पोस्ट बनाएँ।\n3. सात दिन बाद {metric} की तुलना करें।",
                         f"{title} — {metric} plan.\n1. Listing ke hours aur call button check karein.\n2. Ek available service ki post banayein.\n3. Saat din baad {metric} compare karein.")
    elif family in {"research", "compliance"}:
        digest = select_digest(ctx)
        headline, source = text_value(digest.get("title")), text_value(digest.get("source"), 85)
        if not headline or not source:
            return None
        if ctx.kind == "cde_opportunity":
            when = text_value(digest.get("date"), 48).replace("T", " ")
            credits = text_value(data.get("credits"), 12)
            details = [value for value in (when, f"CDE credits: {credits}" if credits else "") if value]
            return Artifact(f"{headline} ({source})." + (f"\n{' · '.join(details)}" if details else ""))
        detail = text_value(digest.get("summary"), 245)
        finding = f"{headline} ({source})." + (f" {detail}" if detail else "")
        message = ("Team draft: Please check which of our current procedures this update covers. Flag any gaps for review before making changes."
                   if family == "compliance" else f"Patient message draft from {title}: At your next visit, we can discuss whether this update applies to you and answer questions about your care.")
        segment = text_value(digest.get("patient_segment"), 75).replace("_", " ")
        content = ctx.category.get("patient_content_library") or []
        if family == "research" and segment:
            finding += f" The source focuses on {segment}."
        if family == "research" and language == "en":
            words = set(normalize(headline).split()) - {"the", "for", "and", "of", "a", "to"}
            for entry in content:
                resource = text_value(entry.get("title"), 95)
                if resource and len(words.intersection(normalize(resource).split())) >= 2:
                    message += f" Suggested supporting handout for review: {resource}."
                    break
        body = localized(language, f"{finding}\n{message}", f"{finding}\n{title} का मसौदा: अगली मुलाक़ात में इस अपडेट पर बात कर सकते हैं।",
                         f"{finding}\n{title} ka draft: Agli visit mein is update par baat kar sakte hain.")
    elif family in {"campaign", "curiosity"}:
        topic = (text_value(note, 90) if family == "curiosity" else text_value(data.get("festival") or data.get("match") or data.get("intent_topic"), 90))
        if not topic:
            return None
        topic = topic.replace("_", " ")
        offer = appropriate_offer(ctx, topic, profile)
        offer_line = localized(language, f" Current offer: {offer}.", f" मौजूदा ऑफ़र: {offer}।",
                               f" Abhi ka offer: {offer}.") if offer else ""
        body = localized(language,
                         f"Post draft for {title}: Planning for {topic}? Message {title} to check availability and find an option that suits you.{offer_line}",
                         f"{title} की पोस्ट: {topic} के लिए योजना बना रहे हैं? उपलब्धता और विकल्प के लिए हमें संदेश भेजें।{offer_line}",
                         f"{title} ka post: {topic} ki planning kar rahe hain? Availability aur options ke liye humein message karein.{offer_line}")
    elif family == "reviews":
        theme = review_topic(text_value(data.get("theme"), 70))
        if not theme:
            return None
        body = localized(language,
                         f"Review reply draft from {title}: Thank you for telling us about {theme}. Please message us privately with your visit details so we can investigate.\nTeam checklist: tag similar reviews, check the visit records, assign a fix, and review new feedback next week.",
                         f"{title} का जवाब: {theme} पर बताने के लिए धन्यवाद। कृपया अपनी मुलाक़ात का विवरण निजी संदेश में भेजें।\nटीम के लिए: वैसी समीक्षाएँ देखें, रिकॉर्ड जाँचें और सुधार की ज़िम्मेदारी तय करें।",
                         f"{title} ka reply: {theme} ke baare mein batane ke liye shukriya. Visit details private message mein bhejein.\nTeam: Similar reviews aur visit records check karke fix assign karein.")
    elif family == "positioning":
        identity = ctx.merchant.get("identity") or {}
        locality = text_value(identity.get("locality") or identity.get("city"), 65)
        body = localized(language,
                         f"Positioning plan for {title}{f' in {locality}' if locality else ''}: Refresh your listing with current services, accurate photos and the main contact button. Highlight one verified service. Compare customer questions and calls over the next week.",
                         f"{title} की योजना: लिस्टिंग में मौजूदा सेवाएँ, सही फ़ोटो और संपर्क बटन अपडेट करें। एक उपलब्ध सेवा प्रमुखता से दिखाएँ। अगले हफ़्ते के सवाल और कॉल की तुलना करें।",
                         f"{title} ka plan: Current services, sahi photos aur contact button update karein. Ek available service highlight karein. Agle hafte ke sawal aur calls compare karein.")
    elif family == "verification":
        path = text_value(data.get("verification_path"), 80).replace("_", " ")
        if not path:
            return None
        body = localized(language,
                         f"Verification checklist for {title}:\n1. Sign in with the account managing the listing.\n2. Check the business name, address and contact information.\n3. Follow the {path} instructions shown in the profile and check its status afterward.",
                         f"{title} की सत्यापन सूची:\n1. लिस्टिंग वाले खाते से साइन इन करें।\n2. नाम, पता और संपर्क जाँचें।\n3. प्रोफ़ाइल में {path} के निर्देश पूरे कर स्टेटस देखें।",
                         f"{title} ki verification checklist:\n1. Listing account se sign in karein.\n2. Naam, address aur contact check karein.\n3. Profile mein {path} ki instructions follow karke status dekhein.")
    elif family == "inventory":
        body = localized(language,
                         f"Stock checklist for {title}: Compare the update with stock on hand, check affected stock records, ask the supplier to confirm replacements, and assign an owner to update the shelf plan.",
                         f"{title} की स्टॉक सूची: मौजूदा स्टॉक और रिकॉर्ड जाँचें। सप्लायर से विकल्प पूछें और स्टॉक योजना की ज़िम्मेदारी तय करें।",
                         f"{title} ki stock checklist: Stock aur records check karein, supplier se options poochhein aur shelf plan ka owner tay karein.")
    elif family == "retention":
        body = localized(language,
                         f"Review plan for {title}: Compare recent calls and bookings with the previous period. Note one feature you use today, one issue to fix, and the current renewal terms before deciding.",
                         f"{title} की समीक्षा: हाल की कॉल और बुकिंग की तुलना पिछली अवधि से करें। फैसला करने से पहले उपयोगी सुविधा, सुधार और नवीनीकरण की शर्तें लिखें।",
                         f"{title} ka review plan: Recent calls aur bookings ko pichhli period se compare karein. Useful feature, ek improvement aur renewal terms likh lein.")
    else:
        topic = text_value(data.get("topic") or data.get("service") or data.get("event") or data.get("title"), 90)
        if not topic:
            return None
        body = localized(language,
                         f"Plan for {title}: Verify the timing of {topic}, assign an owner, and confirm the support customers need before announcing it.",
                         f"{title} की योजना: {topic} का समय जाँचें, ज़िम्मेदारी तय करें और घोषणा से पहले ग्राहकों की ज़रूरतें समझें।",
                         f"{title} ka plan: {topic} ka time verify karein, owner tay karein aur announce karne se pehle customers ki needs samjhein.")
    return Artifact(body)


def revise_artifact(previous: dict[str, Any], instructions: str, revised: Artifact | None = None) -> Artifact | None:
    text = previous["text"]
    request = normalize(instructions)
    if revised and revised.text != text:
        revised_text = revised.text
    elif any(word in request for word in ("short", "concise", "brief", "छोटा", "chhota")):
        segments = text.split("\n")
        if len(segments) >= 4:
            revised_text = segments[0] + "\n" + segments[1].removeprefix("1. ") + " " + segments[-1].split(". ", 1)[-1]
        else:
            revised_text = segments[0].split(". ", 1)[0].rstrip(".") + "."
    elif any(term in request for term in ("remove the offer", "without the offer", "remove the price")):
        revised_text = re.split(r" (?:Current offer:|मौजूदा ऑफ़र:|Abhi ka offer:)", text, maxsplit=1)[0]
    elif any(term in request for term in ("friendlier", "warmer", "more friendly")):
        revised_text = f"Thanks for taking a look.\n{text}"
    else:
        return None
    if revised_text == text:
        return None
    return Artifact(revised_text, int(previous.get("version", 1)) + 1,
                    revised.slot_id if revised else previous.get("slot_id"),
                    revised.slot_label if revised else previous.get("slot_label"), text_value(instructions, 140))
