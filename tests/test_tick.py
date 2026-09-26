from __future__ import annotations

from tests.conftest import push


def load_bundle(client, categories, merchants, trigger, customer=None):
    merchant = merchants[trigger["merchant_id"]]
    assert push(client, "category", merchant["category_slug"], categories[merchant["category_slug"]]).status_code == 200
    assert push(client, "merchant", merchant["merchant_id"], merchant).status_code == 200
    if customer:
        assert push(client, "customer", customer["customer_id"], customer).status_code == 200
    assert push(client, "trigger", trigger["id"], trigger).status_code == 200


def test_tick_generates_grounded_perf_message(client, categories, merchants, triggers):
    trigger = triggers["trg_004_perf_dip_bharat"]
    load_bundle(client, categories, merchants, trigger)

    response = client.post(
        "/v1/tick",
        json={"now": "2026-04-26T10:35:00Z", "available_triggers": [trigger["id"]]},
    )
    assert response.status_code == 200
    actions = response.json()["actions"]
    assert len(actions) == 1
    action = actions[0]
    assert action["merchant_id"] == trigger["merchant_id"]
    assert "50%" in action["body"]
    assert action["send_as"] == "vera"
    assert action["suppression_key"] == trigger["suppression_key"]
    assert "http" not in action["body"].lower()

    duplicate = client.post(
        "/v1/tick",
        json={"now": "2026-04-26T10:40:00Z", "available_triggers": [trigger["id"]]},
    )
    assert duplicate.json() == {"actions": []}


def test_customer_recall_honors_consent_and_attribution(
    client, categories, merchants, customers, triggers
):
    trigger = triggers["trg_003_recall_due_priya"]
    customer = customers[trigger["customer_id"]]
    load_bundle(client, categories, merchants, trigger, customer)

    response = client.post(
        "/v1/tick",
        json={"now": "2026-11-01T10:00:00Z", "available_triggers": [trigger["id"]]},
    )
    action = response.json()["actions"][0]
    assert action["customer_id"] == customer["customer_id"]
    assert action["send_as"] == "merchant_on_behalf"
    assert "Priya" in action["body"]
    assert "complimentary" not in action["body"].lower()


def test_customer_without_consent_is_suppressed(client, categories, merchants, customers, triggers):
    trigger = dict(triggers["trg_003_recall_due_priya"])
    trigger["id"] = "trg_test_no_consent"
    trigger["customer_id"] = "c_015_anonymous_for_m010"
    trigger["merchant_id"] = "m_010_sunrisepharm_pharmacy_lucknow"
    trigger["suppression_key"] = "test:no-consent"
    customer = customers[trigger["customer_id"]]
    load_bundle(client, categories, merchants, trigger, customer)

    response = client.post(
        "/v1/tick",
        json={"now": "2026-11-01T10:00:00Z", "available_triggers": [trigger["id"]]},
    )
    assert response.json() == {"actions": []}


def test_signal_ranker_selects_one_action_per_recipient(client, categories, merchants, triggers):
    low = triggers["trg_001_research_digest_dentists"]
    high = triggers["trg_002_compliance_dci_radiograph"]
    merchant = merchants[high["merchant_id"]]
    push(client, "category", merchant["category_slug"], categories[merchant["category_slug"]])
    push(client, "merchant", merchant["merchant_id"], merchant)
    push(client, "trigger", low["id"], low)
    push(client, "trigger", high["id"], high)

    response = client.post(
        "/v1/tick",
        json={
            "now": "2026-04-26T10:00:00Z",
            "available_triggers": [low["id"], high["id"]],
        },
    )
    actions = response.json()["actions"]
    assert len(actions) == 1
    assert actions[0]["trigger_id"] == high["id"]


def test_placeholder_that_needs_evidence_is_safely_skipped(client, categories, merchants):
    merchant = merchants["m_001_drmeera_dentist_delhi"]
    trigger = {
        "id": "trg_placeholder_competitor",
        "scope": "merchant",
        "kind": "competitor_opened",
        "source": "external",
        "merchant_id": merchant["merchant_id"],
        "customer_id": None,
        "payload": {"placeholder": True, "metric_or_topic": "competitor_opened"},
        "urgency": 2,
        "suppression_key": "competitor:test:placeholder",
        "expires_at": "2026-12-01T00:00:00Z",
    }
    load_bundle(client, categories, merchants, trigger)
    response = client.post(
        "/v1/tick",
        json={"now": "2026-09-01T10:00:00Z", "available_triggers": [trigger["id"]]},
    )
    assert response.json() == {"actions": []}

