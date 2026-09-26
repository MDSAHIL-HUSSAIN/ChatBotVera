from __future__ import annotations

from tests.conftest import push


def test_health_and_versioned_context(client, categories):
    health = client.get("/v1/healthz")
    assert health.status_code == 200
    assert health.json()["contexts_loaded"] == {
        "category": 0,
        "merchant": 0,
        "customer": 0,
        "trigger": 0,
    }

    category = categories["dentists"]
    accepted = push(client, "category", "dentists", category, 1)
    assert accepted.status_code == 200
    assert accepted.json()["accepted"] is True

    duplicate = push(client, "category", "dentists", category, 1)
    assert duplicate.status_code == 409
    assert duplicate.json()["reason"] == "stale_version"

    category_v2 = {**category, "display_name": "Dentistry v2"}
    replacement = push(client, "category", "dentists", category_v2, 2)
    assert replacement.status_code == 200
    assert client.get("/v1/healthz").json()["contexts_loaded"]["category"] == 1


def test_rejects_payload_identity_mismatch(client, categories):
    response = push(client, "category", "wrong-id", categories["dentists"])
    assert response.status_code == 400


def test_metadata_schema(client):
    data = client.get("/v1/metadata").json()
    assert data["team_name"]
    assert isinstance(data["team_members"], list)
    assert data["model"] == "deterministic-fallback"

