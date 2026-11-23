from datetime import datetime

from .contracts import Scope
from .db import json_data, new_id, utcnow
from .events import enqueue
from .memory import (
    advance_scope, blocked, fact_key, fetch_events, history, lexemes, lock_scope, proof,
    refs_for, save_revision, scope_of, scope_params, setting,
)
from .security import Error, Identity, digest, forbidden, get_session, missing, normalized, safe_text, scope_access


def job_identity(row):
    return Identity(row["tenant_id"], row["user_id"], row["service_id"], row["agent_id"], frozenset())


def queue(db, actor, body, *, extraction=False):
    scope = body.scope
    permission = "write" if extraction else "dream"
    scope_access(db, actor, scope, permission, lock=True)
    safe_text(body.reason, *body.focus)
    for session_id in body.session_ids:
        get_session(db, actor, session_id)
    head = db.execute(
        "SELECT version FROM scope_heads WHERE tenant_id=%s AND scope_type=%s AND scope_id=%s",
        scope_params(actor, scope),
    ).fetchone()
    job_id = new_id("dream")
    db.execute(
        """INSERT INTO dream_jobs (tenant_id,id,scope_type,scope_id,user_id,service_id,
                                   agent_id,parameters,state,base_version)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'queued',%s)""",
        (actor.tenant, job_id, scope.type, scope.id, actor.user, actor.service, actor.agent,
         json_data(dict(body.model_dump(mode="json"), extraction=extraction)), head["version"] if head else 0),
    )
    enqueue(db, actor.tenant, "dream", job_id)
    return {"job_id": job_id, "status": "queued"}


def queue_extraction(db, actor, session_id):
    from .contracts import DreamCreate

    if "memory:write" in actor.permissions and setting(db, actor):
        queue(db, actor, DreamCreate(scope=Scope(type="user", id=actor.user),
                                     reason="session_closed", session_ids=[session_id],
                                     publish_policy="auto"), extraction=True)


def job(db, actor, job_id, permission, *, lock=False):
    row = db.execute(
        "SELECT * FROM dream_jobs WHERE tenant_id=%s AND id=%s" + (" FOR UPDATE" if lock else ""),
        (actor.tenant, job_id),
    ).fetchone()
    if not row:
        raise missing()
    scope_access(db, actor, scope_of(row), permission, direct=True, lock=lock)
    if row["parameters"]["extraction"] and actor.user != row["user_id"]:
        raise missing()
    return row


def changes(db, actor, job_id):
    return db.execute(
        "SELECT * FROM dream_changes WHERE tenant_id=%s AND job_id=%s ORDER BY memory_id",
        (actor.tenant, job_id),
    ).fetchall()


def refs_json(events):
    return [{key: event[key] for key in ("session_id", "event_id", "content_hash")} for event in events]


def events_for_job(db, identity, row, now):
    clause = ""
    params = [identity.tenant, scope_of(row).model_dump(), now]
    if row["parameters"]["session_ids"]:
        clause = "AND session_id=ANY(%s)"
        params.append(row["parameters"]["session_ids"])
    refs = db.execute(
        f"""SELECT session_id,id AS event_id FROM session_events WHERE tenant_id=%s
             AND attestation->'scope'=%s AND expires_at>%s AND storage_state IN ('inline','archived') {clause}
             ORDER BY occurred_at DESC, session_id, id LIMIT 1000""",
        [params[0], json_data(params[1]), *params[2:]],
    ).fetchall()
    evidence = fetch_events(db, identity, scope_of(row), refs, now)
    return permitted_event_users(db, identity, evidence)


def permitted_event_users(db, identity, evidence):
    allowed = {}
    result = []
    for event in evidence:
        session_id = event["session_id"]
        if session_id not in allowed:
            row = db.execute(
                """SELECT COALESCE(m.automatic_memory_enabled,true) AS enabled
                   FROM sessions s LEFT JOIN memory_settings m
                     ON m.tenant_id=s.tenant_id AND m.user_id=s.user_id
                   WHERE s.tenant_id=%s AND s.id=%s""", (identity.tenant, session_id),
            ).fetchone()
            allowed[session_id] = row["enabled"]
        if allowed[session_id]:
            result.append(event)
    return result


def inspect_job(db, config, row):
    actor = job_identity(row)
    scope = scope_of(row)
    now = utcnow()
    scope_access(db, actor, scope, "write" if row["parameters"]["extraction"] else "dream")
    if not setting(db, actor, locked=True):
        raise forbidden()
    head = lock_scope(db, actor, scope)
    if head != row["base_version"]:
        raise Error(409, "REVISION_CONFLICT", "Scope changed before analysis")
    groups = {}
    for event in events_for_job(db, actor, row, now):
        attestation = event["attestation"]
        key = (attestation["memory_type"], attestation["subject"], attestation["predicate"],
               normalized(attestation["content"]))
        groups.setdefault(key, []).append(event)
    options = {}
    focus = set(lexemes(" ".join(row["parameters"]["focus"])))
    for (kind, subject, predicate, _content), group in groups.items():
        group = group[:20]
        content = group[0]["attestation"]["content"]
        key = fact_key(config, kind, content, subject, predicate)
        if focus and not focus.intersection(lexemes(content + " " + (subject or ""))):
            continue
        if blocked(db, actor, scope, key, group, check_sources=True) or (
            key != fact_key(config, kind, content)
            and blocked(db, actor, scope, fact_key(config, kind, content), [], check_sources=False)
        ):
            continue
        source = proof(scope, kind, content, group)
        if source:
            options.setdefault(key, []).append((kind, subject, predicate, content, group, source))
    changes_to_stage = []
    for key, alternatives in list(options.items())[:100]:
        current = db.execute(
            """SELECT * FROM memory_items WHERE tenant_id=%s AND scope_type=%s AND scope_id=%s AND fact_key=%s
               AND status IN ('active','stale','candidate') ORDER BY
               CASE status WHEN 'active' THEN 0 WHEN 'stale' THEN 1 ELSE 2 END, updated_at DESC LIMIT 1""",
            (*scope_params(actor, scope), key),
        ).fetchone()
        kind, subject, predicate, content, group, source = alternatives[0]
        contradictory = len(alternatives) > 1 or bool(
            current and current["status"] == "active" and normalized(current["content"]) != normalized(content)
        )
        if contradictory and (not current or current["status"] != "active"):
            continue
        if current and current["status"] == "active" and not contradictory:
            old_refs = refs_for(db, actor, current)
            if {(ref["session_id"], ref["event_id"]) for ref in group} <= {
                (ref["session_id"], ref["event_id"]) for ref in old_refs
            }:
                continue
        operation = {
            "op": "dispute" if contradictory else "verify" if current else "create",
            "content": content, "memory_type": kind, "subject": subject, "predicate": predicate,
            "fact_key": key, "evidence": refs_json(group), "source_type": source,
        }
        memory_id = current["id"] if current else new_id("mem")
        db.execute("INSERT INTO dream_changes VALUES (%s,%s,%s,%s,NULL,%s)",
                   (actor.tenant, row["id"], memory_id, current["revision"] if current else None,
                    json_data(operation)))
        changes_to_stage.append(operation)
    db.execute(
        "UPDATE dream_jobs SET state='awaiting_review',input_hash=%s WHERE tenant_id=%s AND id=%s",
        (digest(config.digest_key, [row["base_version"], changes_to_stage]), actor.tenant, row["id"]),
    )
    if row["parameters"]["publish_policy"] == "auto" and all(
        change["op"] != "dispute" for change in changes_to_stage
    ):
        publish(db, config, actor, dict(row, state="awaiting_review"))


def conflicting(message="Scope or memory revision changed"):
    return Error(409, "REVISION_CONFLICT", message)


def current_item(db, actor, memory_id):
    return db.execute("SELECT * FROM memory_items WHERE tenant_id=%s AND id=%s",
                      (actor.tenant, memory_id)).fetchone()


def publish(db, config, actor, job_row):
    state = job_row["state"]
    if state == "published":
        return {"job_id": job_row["id"], "status": state, "published_version": f'mv_{job_row["published_version"]}'}
    if state != "awaiting_review":
        raise conflicting("Job is not ready to publish")
    scope = scope_of(job_row)
    owner = job_identity(job_row)
    scope_access(db, owner, scope, "write" if job_row["parameters"]["extraction"] else "dream", lock=True)
    if not setting(db, owner, locked=True):
        raise forbidden()
    if lock_scope(db, actor, scope) != job_row["base_version"]:
        raise conflicting()
    now = utcnow()
    for change in changes(db, actor, job_row["id"]):
        operation = change["operation"]
        before = current_item(db, actor, change["memory_id"])
        if (before and before["revision"]) != change["before_revision"] or (
            before and before["status"] == "deleted"
        ):
            raise conflicting()
        events = fetch_events(db, actor, scope, operation["evidence"], now)
        coordinator_events = fetch_events(db, owner, scope, operation["evidence"], now)
        permitted = permitted_event_users(db, owner, coordinator_events)
        if len(events) != len(operation["evidence"]) or len(events) != len(permitted):
            raise conflicting("Job evidence changed")
        source = proof(scope, operation["memory_type"], operation["content"], events)
        if not source or blocked(db, actor, scope, operation["fact_key"], events, check_sources=True):
            raise conflicting("Job evidence changed")
        if operation["op"] == "dispute":
            revised = dict(before, status="stale")
            events = refs_for(db, actor, before)
        else:
            revised = dict(
                before or {}, id=change["memory_id"], scope_type=scope.type, scope_id=scope.id,
                memory_type=operation["memory_type"], content=operation["content"],
                subject=operation["subject"], predicate=operation["predicate"], object_value=None,
                fact_key=operation["fact_key"], tags=before["tags"] if before else [],
                status="active", source_type=source, confidence=0.92, salience=before["salience"] if before else 0.65,
                valid_from=now, expires_at=before["expires_at"] if before else None,
                search_terms=" ".join(lexemes(operation["content"])),
            )
            if revised["expires_at"] and revised["expires_at"] <= now:
                raise conflicting("Job memory expired")
        revision = save_revision(db, actor, revised, events, "Dreaming publication", previous=before)
        db.execute(
            "UPDATE dream_changes SET published_revision=%s WHERE tenant_id=%s AND job_id=%s AND memory_id=%s",
            (revision, actor.tenant, job_row["id"], change["memory_id"]),
        )
    version = advance_scope(db, actor, scope)
    db.execute("UPDATE dream_jobs SET state='published',published_version=%s WHERE tenant_id=%s AND id=%s",
               (version, actor.tenant, job_row["id"]))
    return {"job_id": job_row["id"], "status": "published", "published_version": f"mv_{version}"}


def rollback(db, config, actor, job_row):
    if job_row["state"] != "published":
        raise conflicting("Only published jobs may be rolled back")
    if job_row["rollback_version"]:
        return {"job_id": job_row["id"], "rollback_version": f'mv_{job_row["rollback_version"]}'}
    scope = scope_of(job_row)
    owner = job_identity(job_row)
    scope_access(db, owner, scope, "write" if job_row["parameters"]["extraction"] else "dream", lock=True)
    if not setting(db, owner, locked=True):
        raise forbidden()
    lock_scope(db, actor, scope)
    now = utcnow()
    for change in changes(db, actor, job_row["id"]):
        before = current_item(db, actor, change["memory_id"])
        if not before or before["status"] == "deleted" or before["revision"] != change["published_revision"]:
            raise conflicting()
        if change["before_revision"] is None:
            restored = dict(before, status="archived")
        else:
            older = history(db, actor, dict(before, revision=change["before_revision"]))
            if not older:
                raise conflicting()
            restored = before | older["snapshot"]
            restored["revision"] = change["before_revision"]
            for field in ("valid_from", "expires_at"):
                if restored[field]:
                    restored[field] = datetime.fromisoformat(restored[field])
        refs = refs_for(db, actor, restored)
        events = fetch_events(db, actor, scope, refs, now)
        owner_events = fetch_events(db, owner, scope, refs, now)
        if len(events) != len(refs) or len(permitted_event_users(db, owner, owner_events)) != len(refs):
            raise conflicting("Previous evidence is no longer available")
        if (restored["status"] == "active" and not proof(scope, restored["memory_type"], restored["content"], events)
                or blocked(db, actor, scope, restored["fact_key"], refs, check_sources=True)):
            raise conflicting("Previous memory can no longer be restored")
        if restored["status"] == "active" and restored["expires_at"] and restored["expires_at"] <= now:
            raise conflicting("Previous memory expired")
        save_revision(db, actor, restored, events, "Dreaming rollback", previous=before)
    version = advance_scope(db, actor, scope)
    db.execute("UPDATE dream_jobs SET rollback_version=%s WHERE tenant_id=%s AND id=%s",
               (version, actor.tenant, job_row["id"]))
    return {"job_id": job_row["id"], "rollback_version": f"mv_{version}"}


def describe(db, actor, row):
    scope = scope_of(row)
    now = utcnow()
    diff = []
    for change in changes(db, actor, row["id"]):
        operation = change["operation"]
        if not operation or blocked(db, actor, scope, operation["fact_key"], operation["evidence"], check_sources=True):
            continue
        events = fetch_events(db, actor, scope, operation["evidence"], now)
        if len(events) == len(operation["evidence"]):
            diff.append({"memory_id": change["memory_id"], "op": operation["op"], "content": operation["content"],
                         "before_revision": change["before_revision"],
                         "published_revision": change["published_revision"]})
    return {
        "job_id": row["id"], "status": row["state"], "input_version": f'mv_{row["base_version"]}' if row["base_version"] else None,
        "published_version": f'mv_{row["published_version"]}' if row["published_version"] else None,
        "rollback_version": f'mv_{row["rollback_version"]}' if row["rollback_version"] else None,
        "changes": diff,
    }
