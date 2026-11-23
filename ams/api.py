import logging
import threading
import time
from collections import Counter
from contextlib import asynccontextmanager, contextmanager
from typing import Annotated

import psycopg
import uvicorn
from fastapi import Depends, FastAPI, Header, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import ValidationError
from starlette.exceptions import HTTPException

from . import events, memory, retrieval
from .config import Config
from .contracts import (
    Context, ContextResult, Envelope, ErrorEnvelope, EventBatch, Feedback, Identifier,
    Propose, Scope, ScopeType, Search, SessionCreate, Settings,
)
from .db import json_data, new_id, transaction, utcnow
from .security import Auth, Error, ID_PATTERN, digest, forbidden, get_session, invalid, missing, scope_access

logger = logging.getLogger(__name__)


def audit(db, identity, request_id, operation, resource, details=None):
    db.execute(
        """INSERT INTO audit_log (tenant_id,id,request_id,user_id,service_id,operation,resource_id,details)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
        (identity.tenant, new_id("audit"), request_id, identity.user, identity.service, operation, resource,
         json_data(details or {})),
    )


def mutate(db, config, identity, req, operation, target, key, body, apply):
    if not key or not ID_PATTERN.fullmatch(key):
        raise invalid("A valid Idempotency-Key header is required")
    params = (identity.tenant, identity.user, identity.service, identity.agent, operation, target, key)
    sql_key = "tenant_id=%s AND user_id=%s AND service_id=%s AND agent_id=%s AND operation=%s AND target=%s AND key=%s"
    request_digest = digest(config.digest_key, ["idempotency", body.model_dump(mode="json") if body else None])
    db.execute(
        """INSERT INTO idempotency (tenant_id,user_id,service_id,agent_id,operation,target,key,request_digest)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""", (*params, request_digest),
    )
    entry = db.execute(f"SELECT request_digest,result FROM idempotency WHERE {sql_key} FOR UPDATE", params).fetchone()
    if entry["request_digest"] != request_digest:
        raise Error(409, "IDEMPOTENCY_CONFLICT", "The idempotency key has another request")
    if entry["result"] is not None:
        return entry["result"]
    result = apply()
    resource_id = next((result[key] for key in ("memory_id", "session_id", "deletion_id", "job_id", "export_id")
                        if key in result), target)
    audit(db, identity, req.state.request_id, operation, resource_id)
    db.execute(f"UPDATE idempotency SET result=%s WHERE {sql_key}", (json_data(result), *params))
    return result


def create_app(config=None):
    config = config or Config.from_env()
    auth = Auth(config)
    metrics = Counter()
    metrics_lock = threading.Lock()

    @asynccontextmanager
    async def lifespan(_):
        config.validate()
        yield

    api = FastAPI(
        title="Agent Memory Service", version="0.1.0", lifespan=lifespan,
        responses={status: {"model": ErrorEnvelope} for status in (400, 401, 403, 404, 409, 422, 429, 503)},
    )
    bearer = HTTPBearer(auto_error=False)

    def identity(credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]):
        return auth.authenticate(credentials.credentials if credentials else None)

    @contextmanager
    def tx(actor, *, snapshot=False):
        with transaction(config.database_url, actor.tenant, actor.user, snapshot=snapshot) as db:
            if not db.execute("SELECT 1 FROM tenants WHERE id=%s", (actor.tenant,)).fetchone():
                raise forbidden()
            yield db

    def ok(req, data, warnings=None):
        return {"request_id": req.state.request_id, "data": data, **({"warnings": warnings} if warnings else {})}

    def change(db, actor, req, permission, target, key, body, apply):
        return ok(req, mutate(db, config, actor, req, permission, target, key, body, apply))

    @api.middleware("http")
    async def request_metadata(req, call_next):
        submitted = req.headers.get("X-Request-ID", "")
        req.state.request_id = submitted if ID_PATTERN.fullmatch(submitted) else new_id("req")
        started = time.monotonic()
        response = await call_next(req)
        route = req.scope.get("route")
        label = getattr(route, "path", "unmatched")
        elapsed = time.monotonic() - started
        with metrics_lock:
            metrics[("requests_total", label, response.status_code)] += 1
            metrics[("request_duration_seconds_sum", label, response.status_code)] += elapsed
            for bound in (0.05, 0.1, 0.25, 0.5, 0.8, 1.0, 5.0, float("inf")):
                if elapsed <= bound:
                    metrics[("request_duration_seconds_bucket", label, response.status_code, bound)] += 1
        response.headers["X-Request-ID"] = req.state.request_id
        response.headers["Cache-Control"] = "no-store"
        return response

    @api.exception_handler(Error)
    async def service_error(req, exc):
        from fastapi.responses import JSONResponse

        headers = {"WWW-Authenticate": "Bearer"} if exc.status == 401 else {}
        return JSONResponse(
            status_code=exc.status, headers=headers,
            content={"request_id": req.state.request_id, "error": {"code": exc.code, "message": exc.message}},
        )

    @api.exception_handler(RequestValidationError)
    @api.exception_handler(ValidationError)
    async def request_error(req, exc):
        # Validation details can contain raw transcript or memory values.
        return await service_error(req, invalid("Request fields are invalid"))

    @api.exception_handler(HTTPException)
    async def http_error(req, exc):
        return await service_error(req, missing() if exc.status_code == 404
                                   else Error(exc.status_code, "INVALID_REQUEST", "Invalid HTTP request"))

    @api.exception_handler(psycopg.Error)
    async def database_error(req, exc):
        if exc.sqlstate in ("40001", "40P01", "57014") or isinstance(exc, psycopg.OperationalError):
            logger.warning("Database temporarily unavailable (%s)", exc.sqlstate)
            return await service_error(req, Error(503, "DEPENDENCY_UNAVAILABLE", "Database unavailable"))
        logger.error("Database operation failed (%s) request_id=%s", exc.sqlstate, req.state.request_id)
        return await service_error(req, Error(500, "INTERNAL_ERROR", "Database operation failed"))

    @api.get("/healthz")
    @api.get("/v1/healthz", include_in_schema=False)
    def health(req: Request):
        return ok(req, {"status": "ok"})

    @api.get("/readyz")
    @api.get("/v1/readyz", include_in_schema=False)
    def ready(req: Request):
        with transaction(config.database_url, "", "readiness", snapshot=True) as db:
            db.execute("SELECT version FROM scope_heads LIMIT 0")
            privileges = db.execute(
                """SELECT rolsuper OR rolbypassrls OR EXISTS (
                       SELECT 1 FROM pg_class WHERE oid='memory_items'::regclass
                       AND pg_has_role(current_user,relowner,'MEMBER')
                   ) AS privileged FROM pg_roles WHERE rolname=current_user"""
            ).fetchone()
            if privileges["privileged"]:
                raise Error(503, "DEPENDENCY_UNAVAILABLE", "AMS requires a non-owner runtime database role")
        return ok(req, {"status": "ready"})

    @api.get("/metrics", include_in_schema=False)
    def metrics_endpoint():
        lines = [
            "# TYPE ams_requests_total counter",
            "# TYPE ams_request_duration_seconds histogram",
            "# TYPE ams_context_estimated_tokens_total counter",
        ]
        with metrics_lock:
            for (name, route, status, *extra), value in sorted(metrics.items()):
                labels = f'route="{route}",status="{status}"'
                if extra:
                    bound = "+Inf" if extra[0] == float("inf") else str(extra[0])
                    labels += f',le="{bound}"'
                lines.append(f"ams_{name}{{{labels}}} {value}")
                if name == "requests_total":
                    lines.append(f"ams_request_duration_seconds_count{{{labels}}} {value}")
        return Response("\n".join(lines) + "\n", media_type="text/plain; version=0.0.4")

    @api.post("/v1/sessions")
    def session_create(req: Request, body: SessionCreate, actor=Depends(identity),
                       key: str | None = Header(None, alias="Idempotency-Key")):
        actor.require("session:create")
        with tx(actor) as db:
            for kind in ("project", "team"):
                scope_id = getattr(body, f"{kind}_id")
                if scope_id:
                    scope_access(db, actor, Scope(type=kind, id=scope_id),
                                 "share_events" if body.audience == kind else "read", lock=True)
            return change(db, actor, req, "session:create", body.session_id or "new", key, body,
                          lambda: events.register(db, actor, body, body.session_id or new_id("ses")))

    @api.post("/v1/sessions/{session_id}/close")
    def session_close(req: Request, session_id: Identifier, actor=Depends(identity),
                      key: str | None = Header(None, alias="Idempotency-Key")):
        actor.require("session:close")
        with tx(actor) as db:
            get_session(db, actor, session_id, own=True, lock=True)

            def close():
                result = events.close(db, actor, session_id)
                if config.dreaming:
                    from .dreaming import queue_extraction

                    queue_extraction(db, actor, session_id)
                return result

            return change(db, actor, req, "session:close", session_id, key, None, close)

    @api.post("/v1/events:batch")
    def append_events(req: Request, body: EventBatch, actor=Depends(identity),
                      key: str | None = Header(None, alias="Idempotency-Key")):
        actor.require("event:write")
        with tx(actor) as db:
            session = get_session(db, actor, body.session_id, own=True, lock=True)
            return change(db, actor, req, "event:write", body.session_id, key, body,
                          lambda: events.append(db, config, actor, body, session))

    @api.get("/v1/sessions/{session_id}/events")
    def list_events(req: Request, session_id: Identifier, actor=Depends(identity),
                    after_seq: int = Query(-1, ge=-1, le=2**63 - 1), limit: int = Query(50, ge=1, le=100)):
        actor.require("event:read")
        with tx(actor, snapshot=True) as db:
            get_session(db, actor, session_id)
            return ok(req, events.list_events(db, actor, session_id, after_seq, limit))

    @api.post("/v1/memories")
    def propose(req: Request, body: Propose, actor=Depends(identity),
                key: str | None = Header(None, alias="Idempotency-Key")):
        actor.require("memory:write")
        with tx(actor) as db:
            scope_access(db, actor, body.scope, "write", lock=True)
            return change(db, actor, req, "memory:write", f"{body.scope.type}/{body.scope.id}", key, body,
                          lambda: memory.propose(db, config, actor, body, utcnow()))

    @api.get("/v1/memories")
    def list_items(req: Request, scope_type: ScopeType, scope_id: Identifier, actor=Depends(identity),
                   cursor: Identifier | None = None, limit: int = Query(25, ge=1, le=100)):
        actor.require("memory:read")
        with tx(actor, snapshot=True) as db:
            return ok(req, retrieval.list_memories(db, actor, Scope(type=scope_type, id=scope_id),
                                                   cursor or "", limit, utcnow()))

    @api.post("/v1/memories/search")
    def search_items(req: Request, body: Search, actor=Depends(identity)):
        actor.require("memory:read")
        if body.search_mode == "hybrid" and not config.vector:
            raise invalid("Hybrid search is disabled")
        with tx(actor, snapshot=True) as db:
            scopes = retrieval.authorized_scopes(db, actor, body.scopes)
            now = utcnow()
            items = retrieval.search(db, actor, body, scopes, now)
            warnings = []
            if body.search_mode == "hybrid":
                from .semantic import hybrid

                items, warnings = hybrid(db, config, actor, body, scopes, now, items)
            return ok(req, {"items": items}, warnings)

    @api.get("/v1/memories/{memory_id}")
    def get_item(req: Request, memory_id: Identifier, actor=Depends(identity)):
        actor.require("memory:read")
        with tx(actor, snapshot=True) as db:
            row = memory.lookup(db, actor, memory_id)
            evidence = memory.visible(db, actor, row, utcnow(), management=True)
            if evidence is None:
                raise missing()
            return ok(req, memory.public_item(row, evidence))

    @api.get("/v1/memories/{memory_id}/revisions/{revision}")
    def get_revision(req: Request, memory_id: Identifier, revision: int, actor=Depends(identity)):
        actor.require("memory:audit")
        with tx(actor, snapshot=True) as db:
            row = memory.lookup(db, actor, memory_id)
            row["revision"] = revision
            record = memory.history(db, actor, row)
            if not record:
                raise missing()
            row.update(record["snapshot"])
            refs = memory.refs_for(db, actor, row)
            evidence = memory.fetch_events(db, actor, memory.scope_of(row), refs, utcnow())
            content_allowed = len(evidence) == len(refs) and (
                record["actor_id"] == actor.user or
                (row["status"] != "candidate" and memory.proof(memory.scope_of(row), row["memory_type"],
                                                                row["content"], evidence))
            )
            data = {"memory_id": memory_id, "revision": revision, "status": row["status"],
                    "created_at": record["created_at"], "unavailable_evidence_count": len(refs) - len(evidence),
                    "evidence": [{"session_id": event["session_id"], "event_id": event["event_id"]}
                                 for event in evidence]}
            if content_allowed:
                data.update(content=row["content"], reason=record["reason"])
            return ok(req, data)

    @api.post("/v1/contexts/build", response_model=Envelope[ContextResult], response_model_exclude_unset=True)
    def build_context(req: Request, body: Context, actor=Depends(identity)):
        actor.require("context:read")
        if body.include_index and not config.wiki:
            raise invalid("Navigation index is disabled")
        with tx(actor, snapshot=True) as db:
            session = get_session(db, actor, body.session_id, own=True)
            scopes = retrieval.authorized_scopes(db, actor, body.scopes)
            now = utcnow()
            index = []
            if body.include_index:
                from .representations import index_items

                index = index_items(db, actor, scopes, now)
            result = retrieval.context(db, config, actor, body, session, scopes, now, index)
        with tx(actor) as db:
            audit(db, actor, req.state.request_id, "context:read", result["snapshot_id"],
                  {"scope_versions": result["scope_versions"], "estimated_tokens": result["estimated_tokens"],
                   "item_count": len(result["items"])})
        with metrics_lock:
            metrics[("context_estimated_tokens_total", "/v1/contexts/build", 200)] += result["estimated_tokens"]
        return ok(req, result)

    @api.post("/v1/memories/{memory_id}/feedback")
    def item_feedback(req: Request, memory_id: Identifier, body: Feedback, actor=Depends(identity),
                      key: str | None = Header(None, alias="Idempotency-Key")):
        actor.require("memory:feedback")
        with tx(actor) as db:
            memory.lookup(db, actor, memory_id, "feedback")
            return change(db, actor, req, "memory:feedback", memory_id, key, body,
                          lambda: memory.feedback(db, config, actor, memory_id, body, utcnow()))

    @api.delete("/v1/memories/{memory_id}", status_code=202)
    def delete_item(req: Request, memory_id: Identifier, actor=Depends(identity),
                    key: str | None = Header(None, alias="Idempotency-Key")):
        actor.require("memory:delete")
        with tx(actor) as db:
            row = db.execute("SELECT * FROM memory_items WHERE tenant_id=%s AND id=%s",
                             (actor.tenant, memory_id)).fetchone()
            if not row:
                raise missing()
            scope_access(db, actor, memory.scope_of(row), "delete", direct=True, lock=True)
            if row["status"] == "deleted":
                existing = db.execute(
                    "SELECT requested_by FROM memory_deletions WHERE tenant_id=%s AND memory_id=%s",
                    (actor.tenant, memory_id),
                ).fetchone()
                if not existing or existing["requested_by"] != actor.user:
                    raise missing()
            return change(db, actor, req, "memory:delete", memory_id, key, None,
                          lambda: memory.delete(db, config, actor, row))

    @api.get("/v1/memory-deletions/{deletion_id}")
    def deletion(req: Request, deletion_id: Identifier, actor=Depends(identity)):
        actor.require("memory:delete")
        with tx(actor, snapshot=True) as db:
            row = db.execute("SELECT * FROM memory_deletions WHERE tenant_id=%s AND id=%s AND requested_by=%s",
                             (actor.tenant, deletion_id, actor.user)).fetchone()
            if not row:
                raise missing()
            scope_access(db, actor, memory.scope_of(row), "delete", direct=True)
            return ok(req, {field: row[field] for field in ("status", "created_at", "finished_at")})

    @api.get("/v1/memory-settings")
    def get_settings(req: Request, actor=Depends(identity)):
        actor.require("memory:settings")
        with tx(actor, snapshot=True) as db:
            return ok(req, {"automatic_memory_enabled": memory.setting(db, actor)})

    @api.put("/v1/memory-settings")
    def put_settings(req: Request, body: Settings, actor=Depends(identity),
                     key: str | None = Header(None, alias="Idempotency-Key")):
        actor.require("memory:settings")
        with tx(actor) as db:
            def update():
                db.execute(
                    """INSERT INTO memory_settings VALUES (%s,%s,%s)
                       ON CONFLICT (tenant_id,user_id) DO UPDATE
                       SET automatic_memory_enabled=excluded.automatic_memory_enabled""",
                    (actor.tenant, actor.user, body.automatic_memory_enabled),
                )
                return body.model_dump()

            return change(db, actor, req, "memory:settings", actor.user, key, body, update)

    from .extensions import install

    install(api, config, tx, identity, ok, change)
    return api


def main():
    uvicorn.run("ams.api:create_app", factory=True, host="0.0.0.0", port=8000, access_log=False)
