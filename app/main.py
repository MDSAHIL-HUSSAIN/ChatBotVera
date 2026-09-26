from __future__ import annotations

import json
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse

from app.config import Settings
from app.engine import ConversationEngine, DecisionEngine
from app.models import ContextPush, ReplyRequest, ReplyResponse, TickRequest, TickResponse
from app.store import StateStore


def create_app(settings: Settings | None = None) -> FastAPI:
    cfg = settings or Settings.from_env()
    cfg.ensure_directories()
    started = time.monotonic()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        store = StateStore(cfg.db_path)
        app.state.store = store
        app.state.decision_engine = DecisionEngine(store, cfg)
        app.state.conversation_engine = ConversationEngine(store)
        yield
        store.close()

    app = FastAPI(
        title="Vera Decision Agent",
        version=cfg.version,
        lifespan=lifespan,
    )

    @app.get("/v1/healthz")
    async def healthz():
        return {
            "status": "ok",
            "uptime_seconds": int(time.monotonic() - started),
            "contexts_loaded": app.state.store.context_counts(),
        }

    @app.get("/v1/metadata")
    async def metadata():
        return {
            "team_name": cfg.team_name,
            "team_members": list(cfg.team_members),
            "model": f"{cfg.llm_provider}:{cfg.llm_model}" if cfg.llm_enabled else "deterministic-fallback",
            "approach": "versioned state + eligibility + signal ranking + grounded composition + validation + conversation state machine",
            "contact_email": cfg.contact_email,
            "version": cfg.version,
            "submitted_at": "configured-at-deployment",
        }

    @app.post("/v1/context")
    async def push_context(body: ContextPush):
        if len(json.dumps(body.model_dump(), ensure_ascii=False).encode("utf-8")) > 500 * 1024:
            raise HTTPException(status_code=413, detail="context payload exceeds 500 KB")
        payload_id_fields = {
            "category": "slug",
            "merchant": "merchant_id",
            "customer": "customer_id",
            "trigger": "id",
        }
        payload_id = body.payload.get(payload_id_fields[body.scope])
        if payload_id and payload_id != body.context_id:
            raise HTTPException(status_code=400, detail="context_id does not match payload identity")
        accepted, current_version, stored_at = app.state.store.put_context(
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

    @app.post("/v1/tick", response_model=TickResponse)
    async def tick(body: TickRequest):
        return TickResponse(actions=app.state.decision_engine.tick(body))

    @app.post("/v1/reply", response_model=ReplyResponse, response_model_exclude_none=True)
    async def reply(body: ReplyRequest):
        return app.state.conversation_engine.reply(body)

    @app.post("/v1/teardown")
    async def teardown():
        if not cfg.enable_teardown:
            raise HTTPException(status_code=404, detail="Teardown disabled")
        app.state.store.teardown()
        return {"accepted": True, "state": "cleared"}

    return app


app = create_app()

