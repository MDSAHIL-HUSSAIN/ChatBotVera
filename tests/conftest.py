from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


ROOT = Path(__file__).resolve().parents[1]
DATASET = ROOT / "magicpin-ai-challengev2" / "dataset"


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
    return {
        path.stem: load_json(path)
        for path in (DATASET / "categories").glob("*.json")
    }


@pytest.fixture(scope="session")
def merchants():
    data = load_json(DATASET / "merchants_seed.json")
    return {item["merchant_id"]: item for item in data["merchants"]}


@pytest.fixture(scope="session")
def customers():
    data = load_json(DATASET / "customers_seed.json")
    return {item["customer_id"]: item for item in data["customers"]}


@pytest.fixture(scope="session")
def triggers():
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

