from datetime import timedelta

from .contracts import Scope
from .db import json_data, new_id, utcnow
from .security import Error, digest, document_available, evidence_invalid, forbidden, invalid, redact, safe_text, scope_access


def enqueue(db, tenant, kind, resource_id, session_id=None):
    db.execute(
        "INSERT INTO outbox (tenant_id,id,kind,resource_id,session_id) VALUES (%s,%s,%s,%s,%s)",
        (tenant, new_id("task"), kind, resource_id, session_id),
    )


def register(db, identity, request, session_id):
    row = db.execute(
        """INSERT INTO sessions (tenant_id,id,user_id,service_id,agent_id,project_id,team_id,audience)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING started_at""",
        (identity.tenant, session_id, identity.user, identity.service, identity.agent,
         request.project_id, request.team_id, request.audience),
    ).fetchone()
    if not row:
        raise Error(409, "SESSION_CONFLICT", "Session ID was already registered")
    return {"session_id": session_id, "started_at": row["started_at"]}


def close(db, identity, session_id):
    row = db.execute(
        """UPDATE sessions SET ended_at=COALESCE(ended_at,now())
           WHERE tenant_id=%s AND id=%s RETURNING ended_at""", (identity.tenant, session_id),
    ).fetchone()
    return {"session_id": session_id, "ended_at": row["ended_at"]}


def trusted_service(db, identity):
    return db.execute(
        "SELECT * FROM trusted_services WHERE tenant_id=%s AND service_id=%s",
        (identity.tenant, identity.service),
    ).fetchone() or {}


def audience_covers(session, scope):
    if scope.type == "session":
        return scope.id == session["id"]
    if scope.type == "user":
        return scope.id == session["user_id"]
    return session["audience"] == scope.type and session[f"{scope.type}_id"] == scope.id


def checked_attestation(db, identity, session, event, trust):
    assertion = event.attestation
    if assertion is None:
        return None, None
    if event.sensitivity in ("restricted", "confidential") or not audience_covers(session, assertion.scope):
        raise forbidden()
    action = "write" if assertion.scope.type in ("project", "team") else "read"
    scope_access(db, identity, assertion.scope, action, lock=assertion.scope.type in ("project", "team"))
    safe_text(assertion.content, assertion.subject, assertion.predicate, assertion.environment, assertion.version, assertion.comparison,
              assertion.source_ref, event.tool_name)
    if assertion.kind in ("user_confirmation", "project_decision"):
        if not trust.get("can_attest_user") or event.role != "user" or event.kind != "confirmation":
            raise forbidden()
        safe_text(event.text)
        if assertion.content != event.text.strip():
            raise invalid("A user attestation must match the original safe confirmation event")
        if assertion.kind == "project_decision" and assertion.scope.type not in ("project", "team"):
            raise invalid("A decision attestation requires a shared scope")
        return assertion.model_dump(mode="json"), identity.user
    if not trust.get("can_attest_tool") or event.role != "tool" or not event.tool_name:
        raise forbidden()
    if assertion.kind == "tool_verified":
        if event.kind != "tool_result" or not (assertion.environment and assertion.version):
            raise invalid("Tool verification requires the execution environment and version")
    elif event.kind != "document" or not (assertion.source_ref and assertion.version):
        raise invalid("Document evidence requires a source reference and version")
    elif not document_available(db, identity, assertion.model_dump()):
        raise evidence_invalid()
    if redact(event.text) == "[REDACTED]":
        raise invalid("Attested evidence must have readable supporting content")
    return assertion.model_dump(mode="json"), None


def append(db, config, identity, request, session):
    if sum(len(event.text.encode()) for event in request.events) > 2_000_000:
        raise invalid("Event batch exceeds 2 MB")
    tenant = db.execute("SELECT retention_days FROM tenants WHERE id=%s", (identity.tenant,)).fetchone()
    retention = timedelta(days=tenant["retention_days"] or config.retention_days)
    now = utcnow()
    accepted, replayed = [], []
    trust = trusted_service(db, identity)
    for event in request.events:
        event_data = event.model_dump(mode="json", exclude={"occurred_at"})
        event_data["occurred_at"] = event.occurred_at.astimezone(now.tzinfo).isoformat()
        request_digest = digest(config.digest_key, ["event-request", event_data])
        previous = db.execute(
            """SELECT id,request_digest FROM session_events
               WHERE tenant_id=%s AND session_id=%s AND (id=%s OR seq=%s)""",
            (identity.tenant, request.session_id, event.event_id, event.seq),
        ).fetchall()
        if previous:
            if len(previous) == 1 and previous[0] == {"id": event.event_id, "request_digest": request_digest}:
                replayed.append(event.event_id)
                continue
            raise Error(409, "EVENT_CONFLICT", "The event ID or sequence is already in use")
        if session["ended_at"]:
            raise Error(409, "EVENT_CONFLICT", "The session is closed")
        if event.occurred_at > now + timedelta(minutes=5):
            raise invalid("Event time is in the future")
        attestation, author = checked_attestation(db, identity, session, event, trust)
        expires_at = event.occurred_at + retention
        content = redact(event.text)
        state = "inline"
        if event.sensitivity in ("restricted", "confidential") or expires_at <= now:
            state, content = "expired", None
        elif len(content.encode()) > config.inline_bytes:
            state = "pending_archive"
        content_hash = digest(config.digest_key, ["evidence", content, attestation]) if content else None
        db.execute(
            """INSERT INTO session_events (tenant_id,session_id,id,seq,occurred_at,expires_at,role,
                       kind,excerpt,request_digest,content_hash,storage_state,author_id,tool_name,attestation)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (identity.tenant, request.session_id, event.event_id, event.seq, event.occurred_at, expires_at,
             event.role, event.kind, content[:1000] if state == "pending_archive" else content,
             request_digest, content_hash, state, author if content else None,
             redact(event.tool_name) if event.tool_name and content else None,
             json_data(attestation) if attestation and content else None),
        )
        if state == "pending_archive":
            db.execute("INSERT INTO pending_event_payloads VALUES (%s,%s,%s,%s)",
                       (identity.tenant, request.session_id, event.event_id, content))
            enqueue(db, identity.tenant, "archive", event.event_id, request.session_id)
        accepted.append(event.event_id)
    return {"accepted": accepted, "replayed": replayed}


def list_events(db, identity, session_id, after_seq, limit):
    rows = db.execute(
        """SELECT e.id AS event_id,e.seq,e.occurred_at,e.role,e.kind,
                  CASE WHEN access.visible THEN e.excerpt END AS text_excerpt,
                  CASE WHEN access.visible THEN e.tool_name END AS tool_name,
                  CASE WHEN e.expires_at<=now() THEN 'expired'
                       WHEN access.visible THEN e.storage_state ELSE 'unavailable' END AS storage_state
           FROM session_events e
           CROSS JOIN LATERAL (
               SELECT e.expires_at>now() AND (e.attestation->>'kind' IS DISTINCT FROM 'document_cited' OR EXISTS (
                   SELECT 1 FROM document_sources d WHERE d.tenant_id=e.tenant_id AND d.enabled
                   AND d.source_ref=e.attestation->>'source_ref' AND d.version=e.attestation->>'version'
                   AND d.scope_type=e.attestation->'scope'->>'type' AND d.scope_id=e.attestation->'scope'->>'id'
               )) AS visible
           ) access
           WHERE e.tenant_id=%s AND e.session_id=%s AND e.seq>%s ORDER BY e.seq LIMIT %s""",
        (identity.tenant, session_id, after_seq, limit + 1),
    ).fetchall()
    return {"items": rows[:limit], "next_after_seq": rows[limit - 1]["seq"] if len(rows) > limit else None}
