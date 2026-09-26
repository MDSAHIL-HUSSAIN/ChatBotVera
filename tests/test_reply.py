from __future__ import annotations


def reply(client, conversation_id: str, message: str, turn: int = 2):
    return client.post(
        "/v1/reply",
        json={
            "conversation_id": conversation_id,
            "merchant_id": "m_001_drmeera_dentist_delhi",
            "customer_id": None,
            "from_role": "merchant",
            "message": message,
            "received_at": "2026-04-26T10:42:00Z",
            "turn_number": turn,
        },
    )


def test_explicit_stop_ends(client):
    response = reply(client, "conv_stop", "Not interested. Stop messaging me.")
    assert response.status_code == 200
    assert response.json()["action"] == "end"


def test_commitment_switches_to_execution(client):
    response = reply(client, "conv_intent", "Ok lets do it. Whats next?")
    data = response.json()
    assert data["action"] == "send"
    assert "moving to action" in data["body"].lower()
    assert "would you" not in data["body"].lower()


def test_repeated_auto_reply_exits_even_across_conversation_ids(client):
    message = "Thank you for contacting us! Our team will respond shortly."
    first = reply(client, "conv_auto_1", message, 2).json()
    second = reply(client, "conv_auto_2", message, 3).json()
    third = reply(client, "conv_auto_3", message, 4).json()
    assert first["action"] == "wait"
    assert second["action"] == "wait"
    assert third["action"] == "end"


def test_off_topic_stays_in_scope(client):
    data = reply(client, "conv_gst", "Can you help me with GST filing?").json()
    assert data["action"] == "send"
    assert "outside" in data["body"].lower()
    assert "ca" in data["body"].lower()

