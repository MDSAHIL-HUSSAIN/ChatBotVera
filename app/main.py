from __future__ import annotations

import asyncio
import hmac
import time
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from app.config import Settings
from app.conversation import INTENT_PROMPT_VERSION
from app.engine import PROMPT_VERSION, ConversationEngine, DecisionEngine
from app.llm import LLMClient
from app.models import ContextPush, ReplyRequest, ReplyResponse, TickRequest, TickResponse, parse_timestamp
from app.provenance import build_info
from app.store import StateStore


CONTEXT_SIZE_LIMIT = 500 * 1024


async def expire_idle_sessions(store: StateStore, idle_seconds: int) -> None:
    while True:
        await run_in_threadpool(store.teardown, idle_seconds=idle_seconds)
        await asyncio.sleep(min(60, idle_seconds))


def create_app(settings: Settings | None = None) -> FastAPI:
    cfg = settings or Settings.from_env()
    cfg.ensure_directories()
    started = time.monotonic()
    submitted_at = parse_timestamp(cfg.submitted_at).isoformat() if cfg.submitted_at else None
    build = build_info()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        store = StateStore(cfg.db_path)
        llm = LLMClient(cfg)
        app.state.store = store
        app.state.decision_engine = DecisionEngine(store, cfg, llm)
        app.state.conversation_engine = ConversationEngine(store, cfg, llm)
        cleanup = None
        if cfg.session_idle_seconds > 0:
            await run_in_threadpool(store.teardown, idle_seconds=cfg.session_idle_seconds)
            cleanup = asyncio.create_task(expire_idle_sessions(store, cfg.session_idle_seconds))
        try:
            yield
        finally:
            if cleanup is not None:
                cleanup.cancel()
                with suppress(asyncio.CancelledError):
                    await cleanup
            llm.close()
            store.close()

    app = FastAPI(
        title="Vera Decision Agent",
        version=cfg.version,
        lifespan=lifespan,
    )

    @app.get("/v1/healthz")
    def healthz():
        return {
            "status": "ok",
            "uptime_seconds": int(time.monotonic() - started),
            "contexts_loaded": app.state.store.context_counts(),
        }

    @app.get("/v1/metadata")
    def metadata(response: Response):
        response.headers["Cache-Control"] = "no-store"
        available = app.state.decision_engine.llm.available
        return {
            "team_name": cfg.team_name,
            "team_members": list(cfg.team_members),
            "model": f"{cfg.llm_provider}:{cfg.llm_model}" if available else "deterministic-fallback",
            "approach": "versioned state + eligibility + signal ranking + grounded composition + validation + conversation state machine",
            "contact_email": cfg.contact_email,
            "version": cfg.version,
            "submitted_at": submitted_at,
            "build": build,
            "prompt_versions": {"proactive": PROMPT_VERSION, "reactive": INTENT_PROMPT_VERSION},
            "generation": {"enabled": available, "provider": cfg.llm_provider if available else None,
                           "model": cfg.llm_model if available else None,
                           "timeout_seconds": cfg.llm_timeout_seconds if available else None},
        }

    def save_context(body: ContextPush):
        store = app.state.store
        accepted, current_version, stored_at = store.put_context(
            body.scope, body.context_id, body.version, body.payload, body.delivered_at
        )
        if not accepted:
            return JSONResponse(
                status_code=409,
                content={
                    "accepted": False,
                    "reason": "stale_version",
                    "current_version": current_version,
                },
            )
        return {
            "accepted": True,
            "ack_id": f"ack_{body.context_id}_v{body.version}",
            "stored_at": stored_at,
        }

    @app.post("/v1/context", openapi_extra={"requestBody": {
        "required": True,
        "content": {"application/json": {"schema": ContextPush.model_json_schema()}},
    }})
    async def push_context(request: Request):
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > CONTEXT_SIZE_LIMIT:
                return JSONResponse(status_code=413, content={"accepted": False, "reason": "payload_too_large"})
            raw.extend(chunk)
        try:
            body = ContextPush.model_validate_json(raw)
        except ValidationError as exc:
            problem = exc.errors(include_input=False, include_url=False)[0]
            reason = "invalid_scope" if problem["loc"] == ("scope",) else "invalid_payload"
            return JSONResponse(status_code=400, content={"accepted": False, "reason": reason, "details": problem["msg"]})
        return await run_in_threadpool(save_context, body)

    @app.post("/v1/tick", response_model=TickResponse)
    def tick(body: TickRequest):
        return TickResponse(actions=app.state.decision_engine.tick(body))

    @app.post("/v1/reply", response_model=ReplyResponse, response_model_exclude_none=True)
    def reply(body: ReplyRequest):
        return app.state.conversation_engine.reply(body)

    @app.post("/v1/teardown")
    def teardown(request: Request):
        if not cfg.enable_teardown:
            raise HTTPException(status_code=404, detail="Teardown disabled")
        if cfg.teardown_token and not hmac.compare_digest(
            request.headers.get("Authorization", "").encode(), f"Bearer {cfg.teardown_token}".encode()
        ):
            raise HTTPException(status_code=403, detail="Teardown authorization failed")
        app.state.store.teardown()
        return {"accepted": True, "state": "cleared"}

    return app


app = create_app()

