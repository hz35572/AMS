from fastapi import Depends, Header, Request, Response

from . import dreaming, representations
from .contracts import DreamCreate, ExportCreate, Identifier, Scope, ScopeType
from .db import utcnow
from .security import Error, missing, scope_access


def install(api, config, tx, identity, ok, change):
    def enabled(flag):
        if not flag:
            raise missing()

    @api.post("/v1/dream-jobs", status_code=202)
    def create_dream(req: Request, body: DreamCreate, actor=Depends(identity),
                     key: str | None = Header(None, alias="Idempotency-Key")):
        enabled(config.dreaming)
        actor.require("dream:run")
        if body.publish_policy == "auto":
            actor.require("dream:publish")
        with tx(actor) as db:
            scope_access(db, actor, body.scope, "dream", lock=True)
            return change(db, actor, req, "dream:run", f"{body.scope.type}/{body.scope.id}", key, body,
                          lambda: dreaming.queue(db, actor, body))

    @api.get("/v1/dream-jobs/{job_id}")
    def get_dream(req: Request, job_id: Identifier, actor=Depends(identity)):
        enabled(config.dreaming)
        actor.require("dream:read")
        with tx(actor, snapshot=True) as db:
            return ok(req, dreaming.describe(db, actor, dreaming.job(db, actor, job_id, "dream")))

    @api.post("/v1/dream-jobs/{job_id}/publish")
    def publish_dream(req: Request, job_id: Identifier, actor=Depends(identity),
                      key: str | None = Header(None, alias="Idempotency-Key")):
        enabled(config.dreaming)
        actor.require("dream:publish")
        with tx(actor) as db:
            row = dreaming.job(db, actor, job_id, "dream_publish", lock=True)
            return change(db, actor, req, "dream:publish", job_id, key, None,
                          lambda: dreaming.publish(db, config, actor, row))

    @api.post("/v1/dream-jobs/{job_id}/rollback")
    def rollback_dream(req: Request, job_id: Identifier, actor=Depends(identity),
                       key: str | None = Header(None, alias="Idempotency-Key")):
        enabled(config.dreaming)
        actor.require("dream:publish")
        with tx(actor) as db:
            row = dreaming.job(db, actor, job_id, "dream_publish", lock=True)
            return change(db, actor, req, "dream:rollback", job_id, key, None,
                          lambda: dreaming.rollback(db, config, actor, row))

    @api.get("/v1/wiki/{slug}")
    def get_wiki(req: Request, slug: Identifier, scope_type: ScopeType, scope_id: Identifier,
                 actor=Depends(identity)):
        enabled(config.wiki)
        actor.require("memory:read")
        with tx(actor, snapshot=True) as db:
            return ok(req, representations.wiki(db, actor, Scope(type=scope_type, id=scope_id), slug, utcnow()))

    @api.post("/v1/memory-exports", status_code=202)
    def create_export(req: Request, body: ExportCreate, actor=Depends(identity),
                      key: str | None = Header(None, alias="Idempotency-Key")):
        enabled(config.wiki)
        actor.require("memory:export")
        with tx(actor) as db:
            scope_access(db, actor, body.scope, "export", lock=True)
            return change(db, actor, req, "memory:export", f"{body.scope.type}/{body.scope.id}", key, body,
                          lambda: representations.request_export(db, actor, body))

    @api.get("/v1/memory-exports/{export_id}")
    def get_export(req: Request, export_id: Identifier, actor=Depends(identity)):
        enabled(config.wiki)
        actor.require("memory:export")
        with tx(actor, snapshot=True) as db:
            row = representations.own_export(db, actor, export_id)
            state = row["state"]
            if state == "completed" and representations.export_items(db, actor, row, utcnow()) is None:
                state = "invalidated"
            return ok(req, {"export_id": export_id, "status": state, "created_at": row["created_at"]})

    @api.get("/v1/memory-exports/{export_id}/download")
    def download_export(export_id: Identifier, actor=Depends(identity)):
        enabled(config.wiki)
        actor.require("memory:export")
        with tx(actor, snapshot=True) as db:
            row = representations.own_export(db, actor, export_id)
            if row["state"] in ("pending", "failed"):
                raise Error(409, "EXPORT_UNAVAILABLE", "The export is not available")
            items = representations.export_items(db, actor, row, utcnow())
            if items is None or row["state"] == "invalidated":
                raise missing()
            text, media_type, extension = representations.render_export(row, items)
            return Response(text, media_type=media_type, headers={
                "Content-Disposition": f'attachment; filename="{export_id}.{extension}"',
                "X-Content-Type-Options": "nosniff",
            })
