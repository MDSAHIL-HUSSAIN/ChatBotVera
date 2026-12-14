from __future__ import annotations

from app.store import StateStore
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
    assert duplicate.status_code == 200
    assert duplicate.json() == accepted.json()
    divergent_retry = push(client, "category", "dentists", {**category, "display_name": "Retry"}, 1)
    assert divergent_retry.json() == accepted.json()
    assert client.app.state.store.get_context("category", "dentists")["payload"] == category

    category_v2 = {**category, "display_name": "Dentistry v2"}
    replacement = push(client, "category", "dentists", category_v2, 2)
    assert replacement.status_code == 200
    stale = push(client, "category", "dentists", category, 1)
    assert stale.status_code == 409
    assert stale.json() == {"accepted": False, "reason": "stale_version", "current_version": 2}
    assert client.get("/v1/healthz").json()["contexts_loaded"]["category"] == 1


def test_rejects_payload_identity_mismatch(client, categories):
    response = push(client, "category", "wrong-id", categories["dentists"])
    assert response.status_code == 400


def test_metadata_schema(client):
    data = client.get("/v1/metadata").json()
    assert data["submitted_at"] is None
    assert data["build"]["built_at"] is None or "T" in data["build"]["built_at"]
    assert len(data["build"]["source_sha256"]) == 64
    assert data["generation"]["enabled"] is False and data["prompt_versions"]["proactive"]
    assert data["team_name"]
    assert isinstance(data["team_members"], list)
    assert data["model"] == "deterministic-fallback"


def test_context_persists_across_reopen(tmp_path):
    path = str(tmp_path / "reopen.db")
    store = StateStore(path)
    stored = store.put_context("category", "one", 1, {"slug": "one"}, None)
    store.close()
    reopened = StateStore(path)
    try:
        assert reopened.get_context("category", "one")["stored_at"] == stored[2]
        assert reopened.put_context("category", "one", 1, {"slug": "one", "display_name": "Changed"}, None) == stored
        assert reopened.get_context("category", "one")["payload"] == {"slug": "one"}
    finally:
        reopened.close()
