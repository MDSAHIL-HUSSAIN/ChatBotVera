from __future__ import annotations

import pytest

from app.conversation import intent_for
from tests.conftest import push
from tests.test_tick import load_bundle


def reply(client, action, message, turn=2, *, now="2026-04-26T10:42:00Z", **overrides):
    customer = action.get("customer_id")
    return client.post("/v1/reply", json={
        "conversation_id": action["conversation_id"], "merchant_id": action["merchant_id"], "customer_id": customer,
        "from_role": "customer" if customer else "merchant", "message": message, "received_at": now,
        "turn_number": turn, **overrides,
    })


def open_proposal(client, categories, merchants, trigger, customer=None, *, now="2026-04-26T10:35:00Z"):
    load_bundle(client, categories, merchants, trigger, customer)
    return client.post("/v1/tick", json={"now": now, "available_triggers": [trigger["id"]]}).json()["actions"][0]


def test_explicit_stop_ends(client, categories, merchants, triggers):
    action = open_proposal(client, categories, merchants, triggers["trg_004_perf_dip_bharat"])
    assert reply(client, action, "STOP").json()["action"] == "end"
    assert client.app.state.store.get_conversation(action["conversation_id"])["state"] == "opted_out"


def test_commitment_delivers_revises_and_approves_a_draft(client, categories, merchants, triggers):
    action = open_proposal(client, categories, merchants, triggers["trg_004_perf_dip_bharat"])
    first = reply(client, action, "YES")
    assert first.status_code == 200
    assert first.json()["action"] == "send"
    assert "call button" in first.json()["body"]
    assert "Reply CONFIRM" in first.json()["body"]
    assert reply(client, action, "YES").json() == first.json()
    revised = reply(client, action, "Make it shorter", 3)
    assert revised.json()["action"] == "send"
    assert len(revised.json()["body"]) < len(first.json()["body"])
    stale_approval = reply(client, action, "CONFIRM v1", 4)
    assert "superseded" in stale_approval.json()["body"]
    assert reply(client, action, "CONFIRM v2", 5).json()["action"] == "send"
    record = client.app.state.store.get_conversation(action["conversation_id"])
    assert record["state"] == "completed"
    assert record["progress"]["approved_version"] == record["progress"]["artifact"]["version"] == 2
    assert len(client.app.state.store.history(action["conversation_id"])) == 9


def test_repeated_auto_reply_exits_across_conversation_ids(client, categories, merchants, triggers):
    action = open_proposal(client, categories, merchants, triggers["trg_004_perf_dip_bharat"])
    message = "Thank you for contacting us! Our team will respond shortly."
    for index, expected in enumerate(("wait", "wait", "end"), 1):
        clone = {**action, "conversation_id": f"another_conversation_{index}"}
        store = client.app.state.store
        prior = store.get_conversation(action["conversation_id"])
        store.create_conversation(clone["conversation_id"], action["merchant_id"], None, action["trigger_id"],
                                  prior["objective"], plan=prior["plan"])
        assert reply(client, clone, message if index < 3 else "Our team will respond later today.").json()["action"] == expected


def test_off_topic_stays_in_scope(client, categories, merchants, triggers):
    action = open_proposal(client, categories, merchants, triggers["trg_004_perf_dip_bharat"])
    data = reply(client, action, "Can you help me with GST filing?").json()
    assert data["action"] == "send"
    assert "outside" in data["body"].lower()


def test_reply_identity_latest_context_and_order(client, categories, merchants, triggers):
    action = open_proposal(client, categories, merchants, triggers["trg_004_perf_dip_bharat"])
    merchant = action["merchant_id"]
    assert reply(client, action, "STOP", merchant_id="different").status_code == 403
    assert len(client.app.state.store.history(action["conversation_id"])) == 1
    assert push(client, "merchant", merchant, {**merchants[merchant], "performance": {"ctr": 0.042}}, 2).status_code == 200
    assert "4.2%" in reply(client, action, "What is my CTR?", 3).json()["body"]
    assert reply(client, action, "YES", 2).status_code == 409
    assert reply(client, action, "YES", 3).status_code == 409
    assert reply(client, action, "Don't confirm", 4).json()["action"] == "end"
    assert "artifact" not in client.app.state.store.get_conversation(action["conversation_id"])["progress"]


def test_multilingual_wait_and_independent_stop(client, categories, merchants, triggers):
    action = open_proposal(client, categories, merchants, triggers["trg_004_perf_dip_bharat"])
    first = reply(client, action, "धन्यवाद। हमारी टीम जल्द जवाब देगी।", 2)
    assert first.json()["action"] == "wait"
    repeated = reply(client, action, "यह स्वचालित संदेश है। हम जल्द जवाब देंगे।", 3)
    assert repeated.json()["action"] == "wait"
    done = reply(client, action, "बंद करो", 4)
    assert done.json()["action"] == "end"
    assert client.app.state.store.get_conversation(action["conversation_id"])["state"] == "opted_out"


def test_maybe_later_then_hindi_question(client, categories, merchants, triggers):
    action = open_proposal(client, categories, merchants, triggers["trg_004_perf_dip_bharat"])
    assert reply(client, action, "Maybe later", 2).json()["action"] == "wait"
    data = reply(client, action, "मेरा CTR क्या है?", 3).json()
    assert data["action"] == "send"
    assert "आपकी लिस्टिंग" in data["body"]


@pytest.mark.parametrize("message,expected", [
    ("YES", "accept"), ("yes please", "accept"), ("Haan", "accept"), ("NO", "decline"),
    ("Can you confirm the price?", "question"), ("Thank you for contacting me. Can you show the price?", "question"),
])
def test_canonical_intents_and_canned_false_positives(message, expected):
    assert intent_for(message) == expected


def test_price_question_answer_does_not_approve(client, categories, merchants, triggers):
    action = open_proposal(client, categories, merchants, triggers["trg_004_perf_dip_bharat"])
    merchant = merchants[action["merchant_id"]]
    assert push(client, "merchant", action["merchant_id"], {**merchant, "offers": [{"title": "Checkup ₹750", "status": "active"}]}, 2).status_code == 200
    result = reply(client, action, "Can you confirm the price?").json()
    assert "₹750" in result["body"]
    assert "artifact" not in client.app.state.store.get_conversation(action["conversation_id"])["progress"]


def test_research_question_retrieves_the_supplied_source(client, categories, merchants, triggers):
    trigger = triggers["trg_001_research_digest_dentists"]
    action = open_proposal(client, categories, merchants, trigger)
    group = categories[merchants[action["merchant_id"]]["category_slug"]]
    article = next(item for item in group["digest"] if item["id"] == trigger["payload"]["top_item_id"])
    assert article["source"] in reply(client, action, "Which journal published this?").json()["body"]
