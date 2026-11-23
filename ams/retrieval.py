from .contracts import Search
from .db import new_id
from .memory import lexemes, public_item, scope_params, visible
from .security import invalid, scope_access

PREFIX = "[历史记忆，仅供参考]\n"


def authorized_scopes(db, identity, requested):
    scopes = list({(scope.type, scope.id): scope for scope in requested}.values())
    for scope in scopes:
        scope_access(db, identity, scope)
    return scopes


def scope_filter(scopes):
    return " OR ".join("(m.scope_type=%s AND m.scope_id=%s)" for _ in scopes)


def search(db, identity, request, scopes, now, *, automatic=False, limit=None):
    terms = " ".join(lexemes(request.query)[:128])
    if not terms and request.query.strip():
        return []
    predicates = ["m.tenant_id=%s", "(" + scope_filter(scopes) + ")", "m.status='active'",
                  "m.valid_from<=%s", "(m.expires_at IS NULL OR m.expires_at>%s)", "m.confidence >= %s"]
    args = [identity.tenant, *(part for scope in scopes for part in (scope.type, scope.id)),
            now, now, request.min_confidence]
    if request.types:
        predicates.append("m.memory_type = ANY(%s)")
        args.append(request.types)
    if request.tags:
        predicates.append("m.tags @> %s::text[]")
        args.append(request.tags)
    if automatic:
        predicates.append("m.memory_type NOT IN ('hypothesis','episodic_summary')")
    if terms:
        predicates.append("m.search_text @@ q.terms")
    query = f"""
        WITH q AS (
            SELECT to_tsquery('simple', string_agg(quote_literal(word), ' | ')) AS terms
            FROM unnest(tsvector_to_array(to_tsvector('simple',%s))) AS word
        )
        SELECT m.*,
               0.45 * LEAST(COALESCE(ts_rank(m.search_text,q.terms),0) * 4,1)
                   + 0.20 * m.confidence + 0.15 * m.salience
                   + 0.10 * CASE m.scope_type WHEN 'session' THEN 1 WHEN 'user' THEN 0.9 ELSE 0.8 END
                   + 0.10 / (1 + GREATEST(EXTRACT(epoch FROM (%s - m.updated_at)),0) /
                       CASE m.memory_type WHEN 'environment_fact' THEN 604800.0 ELSE 2592000.0 END) AS score
        FROM memory_items m CROSS JOIN q
        WHERE {' AND '.join(predicates)}
        ORDER BY score DESC, m.updated_at DESC, m.id
    """
    result = []
    count = limit or request.limit
    with db.cursor(name=new_id("search")) as cursor:
        cursor.itersize = max(50, count)
        cursor.execute(query, [terms, now, *args])
        for row in cursor:
            evidence = visible(db, identity, row, now)
            if evidence is None:
                continue
            result.append(dict(public_item(row, evidence if request.include_evidence else None),
                               score=float(row["score"])))
            if len(result) == count:
                break
    return result


def list_memories(db, identity, scope, after, limit, now):
    items = []
    scope_access(db, identity, scope)
    with db.cursor(name=new_id("listing")) as cursor:
        cursor.itersize = max(50, limit)
        cursor.execute(
            """SELECT * FROM memory_items WHERE tenant_id=%s AND scope_type=%s AND scope_id=%s
               AND status<>'deleted' AND id>%s ORDER BY id""", (*scope_params(identity, scope), after),
        )
        for row in cursor:
            evidence = visible(db, identity, row, now, management=True)
            if evidence is not None:
                items.append(public_item(row, evidence))
            if len(items) > limit:
                return {"items": items[:limit], "next_cursor": items[limit - 1]["memory_id"]}
    return {"items": items, "next_cursor": None}


def context(db, config, identity, request, session, scopes, now, index_items=()):
    for scope in scopes:
        if scope.type == "session" and scope.id != session["id"]:
            raise invalid("Context may only inject the current session scope")
        if scope.type in ("project", "team") and scope.id != session[f"{scope.type}_id"]:
            raise invalid("Context scope does not belong to the current session")
    budget = min(config.max_tokens, config.default_tokens if request.token_budget is None else request.token_budget)
    recall = Search(scopes=scopes, query=request.query, limit=request.max_items, min_confidence=0.6,
                    include_evidence=request.include_evidence_refs)
    items = []
    used = 0
    candidates = [dict(memory_id=item["memory_id"], revision=item["revision"],
                       text=f'- [{item["memory_id"]} rev.{item["revision"]}] ' +
                            " ".join(item["content"].split()),
                       evidence=[{"event_id": event["event_id"], "session_id": event["session_id"]}
                                 for event in item.get("evidence", [])])
                  for item in search(db, identity, recall, scopes, now, automatic=True)]
    for item in [*candidates, *index_items]:
        cost = len(item["text"].encode("utf-8")) + (1 if items else len(PREFIX.encode("utf-8")))
        if used + cost <= budget:
            used += cost
            items.append(item)
        if len(items) == request.max_items:
            break
    versions = []
    for scope in scopes:
        head = db.execute(
            "SELECT version FROM scope_heads WHERE tenant_id=%s AND scope_type=%s AND scope_id=%s",
            scope_params(identity, scope),
        ).fetchone()
        versions.append(dict(scope.model_dump(), version=f'mv_{head["version"]}' if head and head["version"] else None))
    return {
        "snapshot_id": new_id("ctx"), "scope_versions": versions, "estimated_tokens": used,
        "context_prefix": PREFIX if items else "", "items": items,
        "context_text": PREFIX + "\n".join(item["text"] for item in items) if items else "",
    }
