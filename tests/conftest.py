from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


ROOT = Path(__file__).resolve().parents[1]
DATASET = Path(os.environ["VERA_TEST_DATASET"]) if "VERA_TEST_DATASET" in os.environ else None


def synthetic_contexts():
    categories = {slug: {"slug": slug, "voice": {"tone": "clear", "taboos": ["guaranteed"]}}
                  for slug in ("dentists", "salons", "restaurants", "gyms", "pharmacies")}
    categories["dentists"]["digest"] = [
        {"id": "d_research", "title": "Review of appointment reminders", "source": "Fixture Journal, April edition"},
        {"id": "d_compliance", "title": "Update to appointment records", "source": "Fixture Bulletin"},
    ]
    meera = "m_001_drmeera_dentist_delhi"
    bharat = "m_002_drbharat_dentist_mumbai"
    pharmacy = "m_010_sunrisepharm_pharmacy_lucknow"
    merchants = {key: {"merchant_id": key, "category_slug": slug,
                       "identity": {"name": name, "languages": ["en"]}, "performance": {"ctr": 0.021}}
                 for key, slug, name in [(meera, "dentists", "Meera Dental"), (bharat, "dentists", "Bharat Dental"),
                                         (pharmacy, "pharmacies", "Sunrise Pharmacy")]}
    return categories, merchants


def synthetic_customers(merchants):
    priya, anonymous = "c_001_priya", "c_015_anonymous_for_m010"
    meera, _, pharmacy = list(merchants)
    return {
        priya: {"customer_id": priya, "merchant_id": meera, "identity": {"name": "Priya", "language_pref": "hi-en mix"},
                "consent": {"opted_in_at": "2026-02-01", "scope": ["recall_reminders"]}},
        anonymous: {"customer_id": anonymous, "merchant_id": pharmacy, "identity": {"name": "Customer"}},
    }


def synthetic_triggers(merchants, customers):
    meera, bharat, _ = list(merchants)
    priya = next(iter(customers))
    entries = [
        ("trg_001_research_digest_dentists", "research_digest", meera, None, {"top_item_id": "d_research"}, 2),
        ("trg_002_compliance_dci_radiograph", "regulation_change", meera, None, {"top_item_id": "d_compliance"}, 5),
        ("trg_003_recall_due_priya", "recall_due", meera, priya, {"service_due": "cleaning", "due_date": "2026-11-12",
          "available_slots": [{"iso": "2026-11-05T14:00:00Z", "label": "5 Nov, 2pm"},
                              {"iso": "2026-11-06T14:00:00Z", "label": "6 Nov, 2pm"}]}, 3),
        ("trg_004_perf_dip_bharat", "perf_dip", bharat, None, {"metric": "calls", "delta_pct": -0.5, "window": "7 days"}, 5),
    ]
    return {key: {"id": key, "kind": kind, "merchant_id": merchant, "customer_id": customer,
                  "scope": "customer" if customer else "merchant", "payload": payload, "urgency": urgency,
                  "expires_at": "2026-12-01T00:00:00Z", "suppression_key": key}
            for key, kind, merchant, customer, payload, urgency in entries}


def load_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture()
def client(tmp_path: Path):
    settings = Settings(
        db_path=str(tmp_path / "test.db"),
        max_actions_per_tick=5,
        max_outreach_per_merchant_24h=10,
        llm_enabled=False,
    )
    with TestClient(create_app(settings)) as test_client:
        yield test_client


@pytest.fixture(scope="session")
def categories():
    if DATASET is None:
        return synthetic_contexts()[0]
    return {
        path.stem: load_json(path)
        for path in (DATASET / "categories").glob("*.json")
    }


@pytest.fixture(scope="session")
def merchants():
    if DATASET is None:
        return synthetic_contexts()[1]
    data = load_json(DATASET / "merchants_seed.json")
    return {item["merchant_id"]: item for item in data["merchants"]}


@pytest.fixture(scope="session")
def customers(merchants):
    if DATASET is None:
        return synthetic_customers(merchants)
    data = load_json(DATASET / "customers_seed.json")
    return {item["customer_id"]: item for item in data["customers"]}


@pytest.fixture(scope="session")
def triggers(merchants, customers):
    if DATASET is None:
        return synthetic_triggers(merchants, customers)
    data = load_json(DATASET / "triggers_seed.json")
    return {item["id"]: item for item in data["triggers"]}


def push(client: TestClient, scope: str, context_id: str, payload: dict, version: int = 1):
    return client.post(
        "/v1/context",
        json={
            "scope": scope,
            "context_id": context_id,
            "version": version,
            "payload": payload,
            "delivered_at": "2026-04-26T09:45:00Z",
        },
    )

