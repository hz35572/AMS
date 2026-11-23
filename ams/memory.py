import re

from .contracts import Scope
from .db import json_data, new_id, utcnow
from .events import audience_covers, enqueue, trusted_service
from .security import (
    Error, digest, document_available, evidence_invalid, forbidden, get_session, invalid, missing, normalized,
    safe_text, scope_access,
)

REVISION_FIELDS = (
    "content", "memory_type", "subject", "predicate", "object_value", "fact_key", "tags", "status",
    "confidence", "salience", "source_type", "valid_from", "expires_at", "search_terms",
)


def scope_of(row):
    return Scope(type=row["scope_type"], id=row["scope_id"])


def scope_params(identity, scope):
    return identity.tenant, scope.type, scope.id


def lock_scope(db, identity, scope):
    params = scope_params(identity, scope)
    db.execute("INSERT INTO scope_heads (tenant_id,scope_type,scope_id) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
               params)
    return db.execute(
        "SELECT version FROM scope_heads WHERE tenant_id=%s AND scope_type=%s AND scope_id=%s FOR UPDATE",
        params,
    ).fetchone()["version"]


def advance_scope(db, identity, scope):
    return db.execute(
        """UPDATE scope_heads SET version=version+1 WHERE tenant_id=%s AND scope_type=%s AND scope_id=%s
           RETURNING version""", scope_params(identity, scope),
    ).fetchone()["version"]


def setting(db, identity, *, locked=False):
    if locked:
        db.execute("INSERT INTO memory_settings (tenant_id,user_id) VALUES (%s,%s) ON CONFLICT DO NOTHING",
                   (identity.tenant, identity.user))
    row = db.execute(
        "SELECT automatic_memory_enabled FROM memory_settings WHERE tenant_id=%s AND user_id=%s"
        + (" FOR UPDATE" if locked else ""), (identity.tenant, identity.user),
    ).fetchone()
    return row["automatic_memory_enabled"] if row else True


def lookup(db, identity, memory_id, action="read"):
    row = db.execute("SELECT * FROM memory_items WHERE tenant_id=%s AND id=%s",
                     (identity.tenant, memory_id)).fetchone()
    if not row or row["status"] == "deleted":
        raise missing()
    scope_access(db, identity, scope_of(row), action, direct=True, lock=action != "read")
    return row


def fetch_events(db, identity, scope, refs, now, *, strict=False):
    rows = []
    sessions = {}
    for ref in refs:
        session_id, event_id = ref["session_id"], ref["event_id"]
        if session_id not in sessions:
            try:
                sessions[session_id] = get_session(db, identity, session_id)
            except Error as exc:
                if exc.status != 404:
                    raise
                sessions[session_id] = None
        session = sessions[session_id]
        row = None
        if session and audience_covers(session, scope):
            row = db.execute(
                """SELECT * FROM session_events WHERE tenant_id=%s AND session_id=%s AND id=%s
                   AND expires_at>%s AND storage_state<>'expired' AND content_hash IS NOT NULL""",
                (identity.tenant, session_id, event_id, now),
            ).fetchone()
        if row and row["attestation"] and row["attestation"]["kind"] == "document_cited":
            if not document_available(db, identity, row["attestation"]):
                row = None
        if not row or ("content_hash" in ref and ref["content_hash"] != row["content_hash"]):
            if strict:
                raise evidence_invalid()
            continue
        row["event_id"] = event_id
        rows.append(row)
    return rows


def refs_for(db, identity, row):
    return db.execute(
        """SELECT session_id,event_id,content_hash FROM memory_evidence
           WHERE tenant_id=%s AND memory_id=%s AND revision=%s ORDER BY session_id,event_id""",
        (identity.tenant, row["id"], row["revision"]),
    ).fetchall()


def proof(scope, memory_type, content, events, *, allow_pending=False, fact=None):
    comparisons = {}
    for event in events:
        attested = event["attestation"]
        if not attested or (not allow_pending and event["storage_state"] == "pending_archive"):
            continue
        if (attested["scope"] != scope.model_dump() or attested["memory_type"] != memory_type
                or normalized(attested["content"]) != normalized(content)):
            continue
        if fact and tuple(normalized(attested.get(field) or "") for field in ("subject", "predicate")) != fact:
            continue
        kind = attested["kind"]
        if memory_type == "user_preference":
            if scope.type == "user" and kind == "user_confirmation" and event["author_id"] == scope.id:
                return "user_confirmed"
        elif memory_type == "project_decision":
            if kind == "project_decision" and event["author_id"]:
                return "user_confirmed"
        elif memory_type == "tested_rule":
            if kind == "tool_verified" and attested["comparison"] and attested["comparison_result"]:
                key = (event["session_id"], event["tool_name"], attested["version"], attested["environment"],
                       attested["comparison"], attested["comparison_result"])
                results = comparisons.setdefault(key, set())
                results.add((attested["condition_present"], attested["outcome"]))
        elif kind == "tool_verified":
            return "tool_verified"
        elif kind == "document_cited":
            return "document_cited"
    for key, results in comparisons.items():
        expected_absent = "fail" if key[-1] == "required" else "pass"
        if results == {(True, "pass"), (False, expected_absent)}:
            return "tool_verified"
    return None


def history(db, identity, row):
    return db.execute(
        """SELECT * FROM memory_revisions WHERE tenant_id=%s AND memory_id=%s AND revision=%s""",
        (identity.tenant, row["id"], row["revision"]),
    ).fetchone()


def visible(db, identity, row, now, *, management=False):
    if row["status"] == "deleted":
        return None
    refs = refs_for(db, identity, row)
    scope = scope_of(row)
    if blocked(db, identity, scope, row["fact_key"], refs, check_sources=row["status"] == "candidate"):
        return None
    evidence = fetch_events(db, identity, scope, refs, now)
    if row["status"] == "candidate":
        if not management or history(db, identity, row)["actor_id"] != identity.user:
            return None
        if len(evidence) != len(refs):
            return None
    elif row["status"] == "active":
        if row["valid_from"] > now or (row["expires_at"] and row["expires_at"] <= now):
            return None
        if not proof(scope, row["memory_type"], row["content"], evidence):
            return None
    elif not (management and proof(scope, row["memory_type"], row["content"], evidence)):
        return None
    return evidence


def public_item(row, evidence=None):
    fields = ("status", "content", "subject", "predicate", "tags", "confidence", "salience", "source_type",
              "revision", "created_at", "updated_at", "valid_from", "expires_at")
    result = {field: row[field] for field in fields}
    result.update(memory_id=row["id"], type=row["memory_type"], scope=scope_of(row).model_dump(),
                  object=row["object_value"])
    if evidence is not None:
        result["evidence"] = [{"session_id": event["session_id"], "event_id": event["event_id"],
                               "storage_state": event["storage_state"]} for event in evidence]
    return result


HAN = r"[\u3400-\u4dbf\u4e00-\u9fff\U00020000-\U000323af]"
LEXEME = re.compile(HAN + "+|[a-z0-9]+(?:[._/:-][a-z0-9]+)*")


def lexemes(value):
    value = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", value) + " " + value
    tokens = {}
    for word in LEXEME.findall(normalized(value)):
        if re.match(HAN, word):
            parts = [word[i:i + 2] for i in range(len(word) - 1)] if len(word) > 1 else [word]
        else:
            parts = [word, *re.findall("[a-z0-9]+", word)]
        tokens.update(dict.fromkeys(part for part in parts if len(part) <= 128))
    return list(tokens)


def fact_key(config, memory_type, content, subject=None, predicate=None):
    key = [subject, predicate] if subject and predicate else [content]
    return digest(config.digest_key, ["memory-fact", memory_type, *map(normalized, key)])


def structured_fact(subject, predicate):
    return (normalized(subject), normalized(predicate)) if subject and predicate else None


def blocked(db, identity, scope, key, refs, *, check_sources):
    params = (*scope_params(identity, scope), key)
    if db.execute(
        """SELECT 1 FROM memory_deletions WHERE tenant_id=%s AND scope_type=%s AND scope_id=%s
           AND fact_keys @> ARRAY[%s]::text[] LIMIT 1""", params,
    ).fetchone():
        return True
    if check_sources:
        for ref in refs:
            if db.execute(
                """SELECT 1 FROM deleted_sources s JOIN memory_deletions d
                   ON d.tenant_id=s.tenant_id AND d.id=s.deletion_id
                   WHERE d.tenant_id=%s AND d.scope_type=%s AND d.scope_id=%s
                     AND s.session_id=%s AND s.event_id=%s LIMIT 1""",
                (*scope_params(identity, scope), ref["session_id"], ref["event_id"]),
            ).fetchone():
                return True
    return False


def save_revision(db, identity, row, evidence, reason, *, previous=None):
    fields = {field: row[field] for field in REVISION_FIELDS}
    names = ", ".join(REVISION_FIELDS)
    placeholders = ", ".join(["%s"] * len(fields))
    if previous is None:
        revision = 1
        db.execute(
            f"""INSERT INTO memory_items (tenant_id,id,scope_type,scope_id,revision,{names})
                VALUES (%s,%s,%s,%s,%s,{placeholders})""",
            (identity.tenant, row["id"], row["scope_type"], row["scope_id"], revision, *fields.values()),
        )
    else:
        revision = previous["revision"] + 1
        db.execute(
            f"""UPDATE memory_items SET ({names})=({placeholders}), revision=%s, updated_at=now()
                WHERE tenant_id=%s AND id=%s""",
            (*fields.values(), revision, identity.tenant, row["id"]),
        )
    db.execute(
        """INSERT INTO memory_revisions (tenant_id,memory_id,revision,snapshot,reason,actor_id,actor_service,actor_agent)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
        (identity.tenant, row["id"], revision, json_data(fields), reason, identity.user, identity.service, identity.agent),
    )
    for event in evidence:
        db.execute("INSERT INTO memory_evidence VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                   (identity.tenant, row["id"], revision, event["session_id"], event["event_id"],
                    event["content_hash"]))
    return revision


def propose(db, config, identity, request, now):
    scope = request.scope
    safe_text(request.content, request.subject, request.predicate, request.object, *request.tags)
    if request.type == "user_preference" and scope.type != "user":
        raise invalid("A personal preference requires a user scope")
    trust = trusted_service(db, identity)
    if (request.trigger == "explicit_user" or request.write_mode == "verified_user_statement") and (
        not trust.get("can_attest_user") or "memory:explicit" not in identity.permissions
    ):
        raise forbidden()
    if request.trigger == "automatic" and not setting(db, identity, locked=True):
        raise Error(403, "AUTOMATIC_MEMORY_DISABLED", "Automatic memory is disabled")
    if request.expires_at and request.expires_at <= now:
        raise invalid("Memory expiration must be in the future")
    lock_scope(db, identity, scope)
    refs = [reference.model_dump() for reference in request.evidence]
    evidence = fetch_events(db, identity, scope, refs, now, strict=True)
    key = fact_key(config, request.type, request.content, request.subject, request.predicate)
    content_key = fact_key(config, request.type, request.content)
    if blocked(db, identity, scope, key, refs, check_sources=True) or (
        content_key != key and blocked(db, identity, scope, content_key, [], check_sources=False)
    ):
        raise Error(409, "MEMORY_TOMBSTONED", "Memory was previously deleted")
    fact = structured_fact(request.subject, request.predicate)
    source = proof(scope, request.type, request.content, evidence, fact=fact)
    if request.write_mode == "verified_user_statement" and not any(
        event["author_id"] == identity.user
        and event["attestation"]
        and event["attestation"]["scope"] == scope.model_dump()
        and event["attestation"]["memory_type"] == request.type
        and normalized(event["attestation"]["content"]) == normalized(request.content)
        for event in evidence
    ):
        raise evidence_invalid()
    same_fact = db.execute(
        """SELECT * FROM memory_items WHERE tenant_id=%s AND scope_type=%s AND scope_id=%s
           AND fact_key=%s AND status IN ('active','stale') ORDER BY updated_at DESC LIMIT 1""",
        (*scope_params(identity, scope), key),
    ).fetchone()
    previous = same_fact if source else None
    if source and same_fact and normalized(same_fact["content"]) != normalized(request.content):
        # Conflicting verified statements require explicit feedback to select a winner.
        if same_fact["status"] == "active":
            save_revision(db, identity, dict(same_fact, status="stale"), refs_for(db, identity, same_fact),
                          "Conflicting evidence", previous=same_fact)
        previous, source = None, None
    if not previous and (not source or not same_fact):
        previous = db.execute(
            """SELECT m.* FROM memory_items m JOIN memory_revisions r ON
                      (r.tenant_id,r.memory_id,r.revision)=(m.tenant_id,m.id,m.revision)
               WHERE m.tenant_id=%s AND m.scope_type=%s AND m.scope_id=%s AND m.fact_key=%s
                 AND m.status='candidate' AND m.content=%s AND r.actor_id=%s
               ORDER BY m.updated_at DESC LIMIT 1""",
            (*scope_params(identity, scope), key, request.content, identity.user),
        ).fetchone()
    if previous and normalized(previous["content"]) == normalized(request.content):
        earlier = fetch_events(db, identity, scope, refs_for(db, identity, previous), now)
        evidence = list({(entry["session_id"], entry["event_id"]): entry for entry in earlier + evidence}.values())
    row = {
        "id": previous["id"] if previous else new_id("mem"), "scope_type": scope.type, "scope_id": scope.id,
        "content": request.content, "memory_type": request.type, "fact_key": key,
        "subject": request.subject, "predicate": request.predicate, "object_value": request.object,
        "tags": request.tags, "status": "active" if source else "candidate",
        "confidence": 0.92 if source else 0.5, "salience": 0.8 if request.trigger == "explicit_user" else 0.65,
        "source_type": source or "unverified", "valid_from": now, "expires_at": request.expires_at,
        "search_terms": " ".join(lexemes(" ".join(
            [request.content, request.subject or "", request.predicate or "", request.object or "", *request.tags]
        ))),
    }
    reason = "Explicit user proposal" if request.trigger == "explicit_user" else "Memory proposal"
    revision = save_revision(db, identity, row, evidence, reason, previous=previous)
    advance_scope(db, identity, scope)
    pending_archive = any(event["storage_state"] == "pending_archive" for event in evidence)
    if not source and pending_archive and proof(scope, request.type, request.content, evidence,
                                                allow_pending=True, fact=fact):
        enqueue(db, identity.tenant, "validate", row["id"])
    return {"memory_id": row["id"], "revision": revision, "status": row["status"],
            "decision": "activated" if source else "accepted_for_validation"}


def feedback(db, config, identity, memory_id, request, now):
    before = lookup(db, identity, memory_id, "feedback")
    scope = scope_of(before)
    lock_scope(db, identity, scope)
    before = lookup(db, identity, memory_id, "feedback")
    if before["revision"] != request.expected_revision:
        raise Error(409, "REVISION_CONFLICT", "Memory revision changed")
    safe_text(request.reason, request.corrected_content)
    row = dict(before)
    evidence = refs_for(db, identity, before)
    if request.action in ("dispute", "mark_stale"):
        if before["status"] != "active":
            raise Error(409, "REVISION_CONFLICT", "Only active memory can be made stale")
        row["status"] = "stale"
    else:
        if before["status"] not in ("active", "candidate", "stale"):
            raise Error(409, "REVISION_CONFLICT", "The memory cannot be confirmed in its current state")
        row["content"] = request.corrected_content or before["content"]
        refs = [ref.model_dump() for ref in request.evidence] if request.evidence else evidence
        evidence = fetch_events(db, identity, scope, refs, now, strict=bool(request.evidence))
        source = proof(scope, before["memory_type"], row["content"], evidence,
                       fact=structured_fact(row["subject"], row["predicate"]))
        if not source:
            raise evidence_invalid()
        row["fact_key"] = fact_key(config, row["memory_type"], row["content"], row["subject"], row["predicate"])
        content_key = fact_key(config, row["memory_type"], row["content"])
        if blocked(db, identity, scope, row["fact_key"], evidence, check_sources=True) or (
            content_key != row["fact_key"] and blocked(db, identity, scope, content_key, [], check_sources=False)
        ):
            raise Error(409, "MEMORY_TOMBSTONED", "Memory was previously deleted")
        duplicate = db.execute(
            """SELECT 1 FROM memory_items WHERE tenant_id=%s AND scope_type=%s AND scope_id=%s
               AND fact_key=%s AND status='active' AND id<>%s""",
            (*scope_params(identity, scope), row["fact_key"], before["id"]),
        ).fetchone()
        if duplicate:
            raise Error(409, "REVISION_CONFLICT", "Another active memory already represents this fact")
        if request.corrected_content:
            row["object_value"] = None
        row.update(status="active", source_type=source, confidence=0.92, valid_from=now,
                   search_terms=" ".join(lexemes(" ".join([row["content"], *row["tags"]]))))
        if row["expires_at"] and row["expires_at"] <= now:
            row["expires_at"] = None
    revision = save_revision(db, identity, row, evidence, request.reason, previous=before)
    advance_scope(db, identity, scope)
    return {"memory_id": memory_id, "revision": revision, "status": row["status"]}


def delete(db, config, identity, row):
    scope = scope_of(row)
    lock_scope(db, identity, scope)
    row = lookup(db, identity, row["id"], "delete")
    memory_id = row["id"]
    deletion_id = new_id("del")
    keys = set()
    versions = db.execute(
        "SELECT snapshot FROM memory_revisions WHERE tenant_id=%s AND memory_id=%s",
        (identity.tenant, memory_id),
    )
    for version in versions:
        snapshot = version["snapshot"]
        keys.update([snapshot["fact_key"], fact_key(config, snapshot["memory_type"], snapshot["content"])])
    db.execute(
        """INSERT INTO memory_deletions (tenant_id,id,memory_id,requested_by,scope_type,scope_id,fact_keys)
           VALUES (%s,%s,%s,%s,%s,%s,%s)""",
        (identity.tenant, deletion_id, memory_id, identity.user, scope.type, scope.id, sorted(keys)),
    )
    db.execute(
        """INSERT INTO deleted_sources SELECT DISTINCT tenant_id,%s,session_id,event_id FROM memory_evidence
           WHERE tenant_id=%s AND memory_id=%s""", (deletion_id, identity.tenant, memory_id),
    )
    db.execute("UPDATE memory_items SET status='deleted',revision=revision+1,updated_at=now() "
               "WHERE tenant_id=%s AND id=%s", (identity.tenant, memory_id))
    advance_scope(db, identity, scope)
    enqueue(db, identity.tenant, "delete", deletion_id)
    return {"deletion_id": deletion_id, "status": "pending"}
