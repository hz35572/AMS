import argparse
import logging
import time

from . import dreaming, memory, representations
from .config import Config
from .db import transaction, utcnow
from .security import Error, ID_PATTERN, Identity, digest, scope_access
from .storage import archive_for

logger = logging.getLogger(__name__)


def archive_event(db, config, store, tenant, task):
    params = (tenant, task["session_id"], task["resource_id"])
    event = db.execute("SELECT * FROM session_events WHERE tenant_id=%s AND session_id=%s AND id=%s FOR UPDATE",
                       params).fetchone()
    if not event or event["storage_state"] != "pending_archive" or event["expires_at"] <= utcnow():
        return
    payload = db.execute(
        "SELECT payload FROM pending_event_payloads WHERE tenant_id=%s AND session_id=%s AND event_id=%s",
        params,
    ).fetchone()["payload"]
    if digest(config.digest_key, ["evidence", payload, event["attestation"]]) != event["content_hash"]:
        raise ValueError("Event integrity check failed")
    key = "transcripts/" + digest(config.digest_key, ["archive-object", *params])
    store.put(key, payload)
    db.execute(
        """UPDATE session_events SET storage_state='archived',object_key=%s
           WHERE tenant_id=%s AND session_id=%s AND id=%s""", (key, *params),
    )
    db.execute("DELETE FROM pending_event_payloads WHERE tenant_id=%s AND session_id=%s AND event_id=%s", params)
    db.execute(
        """UPDATE outbox o SET available_at=clock_timestamp(),finished_at=NULL,attempts=0
           FROM memory_evidence e JOIN memory_items m
             ON (m.tenant_id,m.id,m.revision)=(e.tenant_id,e.memory_id,e.revision)
           WHERE e.tenant_id=%s AND e.session_id=%s AND e.event_id=%s AND m.status='candidate'
             AND o.tenant_id=e.tenant_id AND o.kind='validate' AND o.resource_id=m.id""", params,
    )


def expire_events(db, config, store, tenant):
    event = db.execute(
        """SELECT session_id,id,object_key,storage_state FROM session_events
           WHERE tenant_id=%s AND expires_at<=now() AND storage_state<>'expired'
           ORDER BY expires_at LIMIT 1 FOR UPDATE SKIP LOCKED""", (tenant,),
    ).fetchone()
    if not event:
        return False
    params = (tenant, event["session_id"], event["id"])
    key = event["object_key"]
    if not key and event["storage_state"] == "pending_archive":
        # An object upload may have completed just before a worker lost its transaction.
        key = "transcripts/" + digest(config.digest_key, ["archive-object", *params])
    if key:
        store.delete(key)
    db.execute("DELETE FROM pending_event_payloads WHERE tenant_id=%s AND session_id=%s AND event_id=%s", params)
    db.execute(
        """UPDATE session_events SET storage_state='expired',excerpt=NULL,content_hash=NULL,object_key=NULL,
                  author_id=NULL,tool_name=NULL,attestation=NULL
           WHERE tenant_id=%s AND session_id=%s AND id=%s""", params,
    )
    stale_dependents(db, tenant, event["session_id"], event["id"])
    return True


def stale_dependents(db, tenant, session_id, event_id):
    actor = Identity(tenant, "ams-worker", "ams-worker", "ams-worker", frozenset())
    targets = db.execute(
        """SELECT m.id,m.scope_type,m.scope_id FROM memory_evidence e JOIN memory_items m
             ON (m.tenant_id,m.id,m.revision)=(e.tenant_id,e.memory_id,e.revision)
           WHERE e.tenant_id=%s AND e.session_id=%s AND e.event_id=%s AND m.status='active'
           ORDER BY m.scope_type,m.scope_id,m.id""", (tenant, session_id, event_id),
    ).fetchall()
    for target in targets:
        scope = memory.scope_of(target)
        memory.lock_scope(db, actor, scope)
        current = dreaming.current_item(db, actor, target["id"])
        if current["status"] != "active":
            continue
        evidence = db.execute(
            """SELECT ev.*,e.event_id FROM memory_evidence e JOIN session_events ev
                 ON (ev.tenant_id,ev.session_id,ev.id)=(e.tenant_id,e.session_id,e.event_id)
               WHERE e.tenant_id=%s AND e.memory_id=%s AND e.revision=%s
                 AND ev.expires_at>now() AND ev.storage_state IN ('inline','archived')
                 AND e.content_hash=ev.content_hash""", (tenant, current["id"], current["revision"]),
        ).fetchall()
        if not memory.proof(scope, current["memory_type"], current["content"], evidence):
            memory.save_revision(db, actor, dict(current, status="stale"), memory.refs_for(db, actor, current),
                                 "Supporting evidence expired", previous=current)
            memory.advance_scope(db, actor, scope)


def expire_note(db, tenant):
    actor = Identity(tenant, "ams-worker", "ams-worker", "ams-worker", frozenset())
    target = db.execute(
        """SELECT id,scope_type,scope_id FROM memory_items WHERE tenant_id=%s AND status='active'
           AND expires_at<=now() ORDER BY expires_at,id LIMIT 1""", (tenant,),
    ).fetchone()
    if not target:
        return False
    scope = memory.scope_of(target)
    memory.lock_scope(db, actor, scope)
    current = dreaming.current_item(db, actor, target["id"])
    if current["status"] == "active" and current["expires_at"] and current["expires_at"] <= utcnow():
        memory.save_revision(db, actor, dict(current, status="stale"), memory.refs_for(db, actor, current),
                             "Memory expired", previous=current)
        memory.advance_scope(db, actor, scope)
    return True


def erase_memory(db, tenant, deletion_id):
    row = db.execute("SELECT * FROM memory_deletions WHERE tenant_id=%s AND id=%s FOR UPDATE",
                     (tenant, deletion_id)).fetchone()
    if not row or row["status"] == "completed":
        return
    memory_id = row["memory_id"]
    params = (tenant, memory_id)
    db.execute("DELETE FROM memory_embeddings WHERE tenant_id=%s AND memory_id=%s", params)
    db.execute("DELETE FROM memory_evidence WHERE tenant_id=%s AND memory_id=%s", params)
    db.execute("UPDATE memory_revisions SET snapshot='{}',reason='Deleted' WHERE tenant_id=%s AND memory_id=%s",
               params)
    db.execute(
        """UPDATE memory_items SET content='', subject=NULL, predicate=NULL, object_value=NULL,
                  tags='{}', search_terms='' WHERE tenant_id=%s AND id=%s AND status='deleted'""", params,
    )
    db.execute(
        """UPDATE dream_changes c SET operation='{}' FROM dream_jobs j
           WHERE (j.tenant_id,j.id)=(c.tenant_id,c.job_id) AND c.tenant_id=%s
             AND (c.memory_id=%s OR (j.scope_type=%s AND j.scope_id=%s
                  AND (c.operation->>'fact_key'=ANY(%s) OR EXISTS (
                      SELECT 1 FROM deleted_sources s
                      WHERE s.tenant_id=c.tenant_id AND s.deletion_id=%s AND
                        c.operation->'evidence' @> jsonb_build_array(
                            jsonb_build_object('session_id',s.session_id,'event_id',s.event_id)
                        )
                  ))))""",
        (tenant, memory_id, row["scope_type"], row["scope_id"], row["fact_keys"], deletion_id),
    )
    db.execute(
        """UPDATE memory_exports x SET state='invalidated' FROM export_dependencies d
           WHERE (x.tenant_id,x.id)=(d.tenant_id,d.export_id) AND d.tenant_id=%s AND d.memory_id=%s""",
        params,
    )
    db.execute("DELETE FROM export_dependencies WHERE tenant_id=%s AND memory_id=%s", params)
    db.execute("UPDATE memory_deletions SET status='completed',finished_at=now() WHERE tenant_id=%s AND id=%s",
               (tenant, deletion_id))


def source_identity(tenant, revision):
    return Identity(tenant, revision["actor_id"], revision["actor_service"], revision["actor_agent"], frozenset())


def validate_candidate(db, tenant, memory_id):
    row = db.execute("SELECT * FROM memory_items WHERE tenant_id=%s AND id=%s AND status='candidate'",
                     (tenant, memory_id)).fetchone()
    if not row:
        return
    revision = memory.history(db, Identity(tenant, "worker", "worker", "worker", frozenset()), row)
    actor = source_identity(tenant, revision)
    scope = memory.scope_of(row)
    scope_access(db, actor, scope, "write", lock=True)
    if revision["reason"] != "Explicit user proposal" and not memory.setting(db, actor, locked=True):
        return
    memory.lock_scope(db, actor, scope)
    current = dreaming.current_item(db, actor, memory_id)
    if current["revision"] != row["revision"]:
        return
    now = utcnow()
    refs = memory.refs_for(db, actor, row)
    events = memory.fetch_events(db, actor, scope, refs, now)
    if memory.blocked(db, actor, scope, row["fact_key"], refs, check_sources=True):
        return
    if any(event["storage_state"] == "pending_archive" for event in events):
        raise RuntimeError("Evidence is still awaiting archival")
    source = memory.proof(scope, row["memory_type"], row["content"], events,
                          fact=memory.structured_fact(row["subject"], row["predicate"]))
    if not source or (row["expires_at"] and row["expires_at"] <= now):
        return
    duplicate = db.execute(
        """SELECT 1 FROM memory_items WHERE tenant_id=%s AND scope_type=%s AND scope_id=%s
           AND fact_key=%s AND status IN ('active','stale') AND id<>%s""",
        (*memory.scope_params(actor, scope), row["fact_key"], row["id"]),
    ).fetchone()
    if not duplicate:
        memory.save_revision(db, actor, dict(row, status="active", source_type=source, confidence=0.92),
                             events, "Archive evidence validated", previous=row)
        memory.advance_scope(db, actor, scope)


def run_task(db, config, store, tenant, task):
    kind, resource = task["kind"], task["resource_id"]
    if kind == "archive":
        archive_event(db, config, store, tenant, task)
    elif kind == "delete":
        erase_memory(db, tenant, resource)
    elif kind == "validate":
        validate_candidate(db, tenant, resource)
    elif kind == "dream" and config.dreaming:
        row = db.execute("SELECT * FROM dream_jobs WHERE tenant_id=%s AND id=%s FOR UPDATE",
                         (tenant, resource)).fetchone()
        if row["state"] == "queued":
            dreaming.inspect_job(db, config, row)
    elif kind == "export" and config.wiki:
        row = db.execute("SELECT * FROM memory_exports WHERE tenant_id=%s AND id=%s FOR UPDATE",
                         (tenant, resource)).fetchone()
        if row["state"] == "pending":
            representations.generate_export(db, row)
    else:
        raise ValueError("Task kind is unknown or disabled")


def process_one(config, tenant, store):
    with transaction(config.database_url, tenant, "ams-worker") as db:
        kinds = ["archive", "delete", "validate"]
        if config.dreaming:
            kinds.append("dream")
        if config.wiki:
            kinds.append("export")
        task = db.execute(
            """SELECT * FROM outbox WHERE tenant_id=%s AND kind=ANY(%s)
               AND finished_at IS NULL AND available_at<=now() ORDER BY available_at,id
               LIMIT 1 FOR UPDATE SKIP LOCKED""", (tenant, kinds),
        ).fetchone()
        if not task:
            return expire_events(db, config, store, tenant) or expire_note(db, tenant)
        try:
            with db.transaction():
                run_task(db, config, store, tenant, task)
        except Exception as exc:
            retry(db, tenant, task, exc)
        else:
            db.execute("UPDATE outbox SET finished_at=now() WHERE tenant_id=%s AND id=%s", (tenant, task["id"]))
        return True


def retry(db, tenant, task, exc):
    kind = task["kind"]
    attempts = task["attempts"] + 1
    final = kind != "archive" and (attempts >= 8 or isinstance(exc, Error) and exc.status < 500)
    logger.warning("Task %s (%s) attempt %s failed with %s", task["id"], kind, attempts, type(exc).__name__)
    db.execute(
        """UPDATE outbox SET attempts=%s, available_at=now()+(%s * interval '1 second'),
                 finished_at=CASE WHEN %s THEN now() ELSE NULL END WHERE tenant_id=%s AND id=%s""",
        (attempts, 2**min(10, attempts), final, tenant, task["id"]),
    )
    if final and kind != "validate":
        table, field = {"delete": ("memory_deletions", "status"), "dream": ("dream_jobs", "state"),
                        "export": ("memory_exports", "state")}[kind]
        db.execute(f"UPDATE {table} SET {field}='failed' WHERE tenant_id=%s AND id=%s",
                   (tenant, task["resource_id"]))


def main():
    parser = argparse.ArgumentParser(description="Process authorized AMS tenant queues")
    parser.add_argument("--tenant", action="append", required=True)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    if not all(ID_PATTERN.fullmatch(tenant) for tenant in args.tenant):
        parser.error("Invalid tenant ID")
    logging.basicConfig(level=logging.INFO)
    config = Config.from_env()
    config.validate()
    store = archive_for(config)
    while True:
        did_work = False
        for tenant in args.tenant:
            try:
                worked = process_one(config, tenant, store)
                if not worked and config.vector:
                    from .semantic import index_one

                    worked = index_one(config, tenant)
                did_work = did_work or worked
            except Exception as exc:
                logger.warning("Worker iteration failed with %s", type(exc).__name__)
                if args.once:
                    raise
        if args.once:
            return
        if not did_work:
            time.sleep(1)
