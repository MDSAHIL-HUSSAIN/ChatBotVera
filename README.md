# Vera Decision Agent

A stateful HTTP service for the magicpin AI Challenge. It implements the testing brief's context, tick, reply, health, and metadata contracts, plus the optional teardown hook.

## Design

The service deliberately separates deterministic policy from language generation:

1. Store the latest version of category, merchant, customer, and trigger context in SQLite.
2. Resolve current context at tick time.
3. Apply expiry, consent, opt-out, deduplication, and fatigue checks.
4. Rank competing signals and select at most one per recipient per tick.
5. Create a small evidence-backed engagement plan.
6. Compose through Google Gemini or a deterministic fallback.
7. Validate the result, store the conversation, and activate semantic suppression.
8. Handle replies with deterministic stop, auto-reply, commitment, hostility, and off-topic transitions.

URLs are disabled by default because the supplied package conflicts on URL policy and the API examples classify URLs as a hard failure.

## Run locally

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
uvicorn app.main:app --host 0.0.0.0 --port 8080 --env-file .env
```

Environment variables are read directly by the process. PowerShell example:

```powershell
$env:VERA_TEAM_NAME = "MD SAHIL HUSSAIN"
$env:VERA_TEAM_MEMBERS = "MD SAHIL HUSSAIN"
$env:VERA_CONTACT_EMAIL = "md.sahil.ug23@nsut.ac.in"
$env:VERA_LLM_ENABLED = "true"
$env:VERA_LLM_PROVIDER = "gemini"
$env:VERA_LLM_API_KEY = "..."
$env:VERA_LLM_MODEL = "gemini-3.5-flash-lite"
uvicorn app.main:app --host 0.0.0.0 --port 8080
```

Without an API key, all endpoints remain functional and message generation uses grounded deterministic fallbacks.

## Test

```powershell
pytest -q
```

With the local server running, execute a complete seeded scenario:

```powershell
.\scripts\demo_test.ps1
```

The tests use the supplied challenge seed records and cover:

- health and metadata schemas;
- version conflicts and atomic replacement;
- grounded merchant and customer messages;
- customer consent and attribution;
- signal ranking and duplicate suppression;
- safe handling of placeholder triggers;
- stop, commitment, auto-reply, and off-topic replay behavior.

## Deployment

Build and run the included container:

```powershell
docker build -t vera-agent .
docker run --rm -p 8080:8080 --env-file .env -v vera-data:/app/data vera-agent
```

Persist `/app/data` so context and conversations survive process restarts during evaluation. Do not expose the SQLite database publicly. The included `render.yaml` uses an always-on paid instance and a persistent disk because free Render services can sleep, which is unsafe for the challenge health checks.

## Contract choices made for ambiguous source material

- The persistent HTTP testing brief takes precedence over the older static JSONL submission description.
- Same or older context versions return `409 stale_version`, matching the API examples.
- URLs are rejected by default.
- The implementation aims for a sub-10-second LLM call even though the outer documented limit is 30 seconds.
- `available_triggers` are still checked against their `expires_at` value.
- Case-study facts are never copied unless they exist in the runtime context.

