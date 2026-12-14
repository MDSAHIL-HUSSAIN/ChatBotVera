# ChatBotVera

Vera is a stateful HTTP agent for the magicpin AI Challenge. It uses merchant, customer, category, and trigger context to decide whether an outreach message is useful and authorized. It then handles replies using the conversation history and latest context. The API returns proposed messages and drafts for the caller to deliver or review.

## Architecture

```mermaid
flowchart LR
    Judge["Evaluator"] -->|Context| API["FastAPI"]
    API --> State[("SQLite")]
    Judge -->|Tick| API
    API --> Tick["Context resolution → Eligibility → Ranking"]
    State --> Tick
    Tick --> Compose["Evidence-backed plan and approved copy"]
    Compose -.-> Gemini["Gemini"]
    Compose --> Commit["Validate and commit action"]
    Commit --> State
    Judge -->|Reply| API
    API --> Reply["Intent → Current-context answer or draft"]
    State <--> Reply
    Reply -.-> Gemini
```

| Component | Responsibility |
| --- | --- |
| [API and schemas](app/main.py) | Accepts context, ticks, and replies. Validates payloads and exposes health, metadata, and OpenAPI documentation. |
| [State store](app/store.py) | Persists context, conversations, recipient preferences, and suppression records. Retries of the same context revision return the original acknowledgment. Older revisions return HTTP 409. |
| [Decision engine](app/engine.py) | Checks expiry, customer consent, opt-outs, deduplication, and contact limits before ranking candidates by evidence, timing, relevance, and recipient history. Selects at most one action per recipient per tick. |
| [Evidence and engagement](app/engagement.py) | Builds a plan from the supplied facts and selects an appropriate next step. Customer-facing messages identify the merchant they represent. |
| [Gemini integration](app/llm.py) | Selects among approved proactive messages and helps classify ambiguous replies. Provider work is bounded. The service uses approved templates or deterministic reply handling when Gemini is unavailable. |
| [Conversation handling](app/conversation.py) and [drafts](app/actions.py) | Answers supported questions from current context. Handles opt-outs, delayed replies, draft preparation, revisions, and explicit approval. Approval records the draft for review. |

## Start a local evaluator instance

Create and activate a Python environment. On macOS or Linux, use `source .venv/bin/activate` for the activation step.

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python -m uvicorn app.main:app --host 127.0.0.1 --port 8080
```

Open the local [interactive API docs](http://127.0.0.1:8080/docs). For a quick public check, use [health](https://chatbotvera.onrender.com/v1/healthz) or [metadata](https://chatbotvera.onrender.com/v1/metadata). Run the write examples below locally.

The local API works without credentials. For Gemini-assisted evaluation, copy [`.env.example`](.env.example) to `.env`, set `VERA_LLM_ENABLED=true` and supply `VERA_LLM_API_KEY` privately. Add `--env-file .env` to the server command. Use `VERA_DB_PATH` to select an isolated SQLite file.

## Run an end-to-end smoke test

Save this snippet as `vera_smoke.py` and run `python vera_smoke.py` in a second terminal. It uses only Python’s standard library and creates unique fixture IDs, so it can be run repeatedly without clearing state.

```python
import json
from datetime import datetime, timedelta, timezone
from urllib.request import Request, urlopen
from uuid import uuid4

BASE_URL = "http://127.0.0.1:8080"
now = datetime.now(timezone.utc).replace(microsecond=0)
suffix = uuid4().hex[:8]
category_id = f"salon-smoke-{suffix}"
merchant_id = f"merchant-smoke-{suffix}"
trigger_id = f"trigger-smoke-{suffix}"


def api(path, body=None):
    data = None if body is None else json.dumps(body).encode("utf-8")
    request = Request(BASE_URL + path, data=data, headers={"Content-Type": "application/json"})
    with urlopen(request, timeout=30) as response:
        return json.load(response)


def push(scope, identifier, payload):
    result = api("/v1/context", {
        "scope": scope, "context_id": identifier, "version": 1,
        "delivered_at": now.isoformat(), "payload": payload,
    })
    assert result["accepted"], result


assert api("/v1/healthz")["status"] == "ok"
print("Configured generation:", api("/v1/metadata")["model"])

push("category", category_id, {"slug": category_id})
push("merchant", merchant_id, {
    "merchant_id": merchant_id, "category_slug": category_id,
    "identity": {"name": "Example Salon", "owner_first_name": "Anu", "languages": ["en"]},
})
push("trigger", trigger_id, {
    "id": trigger_id, "scope": "merchant", "merchant_id": merchant_id,
    "kind": "perf_dip", "urgency": 4, "expires_at": (now + timedelta(days=1)).isoformat(),
    "payload": {"metric": "calls", "delta_pct": -0.25, "window": "7d"},
})

tick = {"now": now.isoformat(), "available_triggers": [trigger_id]}
action, = api("/v1/tick", tick)["actions"]
assert "25%" in action["body"], action
print("Outreach:", action["body"])
assert api("/v1/tick", tick)["actions"] == [], "Repeat tick should be suppressed"

for turn, message in enumerate(("YES", "CONFIRM"), start=1):
    reply = api("/v1/reply", {
        "conversation_id": action["conversation_id"], "merchant_id": merchant_id,
        "from_role": "merchant", "message": message, "turn_number": turn,
        "received_at": (now + timedelta(seconds=turn)).isoformat(),
    })
    assert reply["action"] == "send", reply
    expected = "CONFIRM" if turn == 1 else "Approved and saved"
    assert expected in reply["body"], reply
    print(f"Reply {turn}:", reply["body"])

print("Passed: context ingestion, grounded outreach, repeat suppression, and draft approval.")
```

## API and additional checks

| Endpoint | What to check |
| --- | --- |
| `GET /v1/healthz` | The service returns `status: ok` and context counts. |
| `GET /v1/metadata` | Inspect configured generation and build provenance. |
| `POST /v1/context` | Send category, merchant, trigger, and customer context as needed. Repeated context revisions preserve the acknowledgment. |
| `POST /v1/tick` | Submit trigger IDs and a timestamp. Inspect the selected actions, or an empty array when nothing qualifies. |
| `POST /v1/reply` | Use the conversation ID from a real tick and an increasing turn number. Replies can return `send`, `wait`, or `end`. |

Run `python -m pytest -q` for regression tests covering context persistence, grounding, ranking, recipient authorization, and reply handling. The suite uses bundled synthetic fixtures by default. To use the challenge seed files, point `VERA_TEST_DATASET` at the organizer's `dataset` directory before running the suite.

For manual checks, try an expired trigger or a customer trigger without the required consent and expect no outreach. Send `STOP` in an open conversation and expect it to end. The optional `POST /v1/teardown` endpoint clears stored evaluation state. Use it only on a disposable local instance.
