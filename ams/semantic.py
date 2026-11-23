import math

import httpx

from . import memory, retrieval
from .db import transaction, utcnow
from .security import Error, Identity, redact, scope_access


def embedding(config, text):
    headers = {"Authorization": f"Bearer {config.embedding_key}"} if config.embedding_key else {}
    response = httpx.post(config.embedding_url, headers=headers, timeout=2,
                          json={"model": config.embedding_model, "input": text})
    response.raise_for_status()
    vector = response.json()["data"][0]["embedding"]
    if not isinstance(vector, list) or not 1 <= len(vector) <= 4096:
        raise ValueError("Invalid embedding dimensions")
    if any(type(component) not in (int, float) or not math.isfinite(component) for component in vector):
        raise ValueError("Non-finite embedding")
    length = math.hypot(*vector)
    if not length:
        raise ValueError("Empty embedding")
    return [component / length for component in vector]


def hybrid(db, config, actor, body, scopes, now, keywords):
    if not body.query.strip():
        return keywords, []
    try:
        vector = embedding(config, redact(body.query))
    except (httpx.HTTPError, ValueError, KeyError, TypeError, IndexError):
        return keywords, ["VECTOR_DEPENDENCY_UNAVAILABLE"]
    params = [
        vector, actor.tenant, config.embedding_model, len(vector), body.min_confidence,
        *(part for scope in scopes for part in (scope.type, scope.id)), body.types, body.types, body.tags,
    ]
    rows = db.execute(
        f"""SELECT m.* FROM memory_embeddings e JOIN memory_items m
              ON (e.tenant_id,e.memory_id,e.revision)=(m.tenant_id,m.id,m.revision)
            CROSS JOIN LATERAL (
                SELECT sum(a * b) AS similarity FROM unnest(e.embedding, %s::real[]) AS pair(a,b)
            ) AS rank
            WHERE e.tenant_id=%s AND e.model=%s AND array_length(e.embedding,1)=%s
              AND m.status='active' AND m.confidence>=%s AND ({retrieval.scope_filter(scopes)})
              AND (cardinality(%s::text[])=0 OR m.memory_type=ANY(%s::text[])) AND m.tags @> %s::text[]
            ORDER BY rank.similarity DESC,m.id LIMIT 250""", params,
    ).fetchall()
    if not rows:
        return keywords, ["VECTOR_INDEX_PENDING"]
    matches = []
    for row in rows:
        events = memory.visible(db, actor, row, now)
        if events is not None:
            matches.append(memory.public_item(row, events if body.include_evidence else None))
    scores, items = {}, {}
    for ranking in (keywords, matches):
        for position, item in enumerate(ranking, start=1):
            identifier = item["memory_id"]
            scores[identifier] = scores.get(identifier, 0) + 1 / (60 + position)
            items[identifier] = item
    order = sorted(scores, key=lambda identifier: (-scores[identifier], identifier))
    return [dict(items[identifier], score=scores[identifier]) for identifier in order[:body.limit]], []


def index_one(config, tenant):
    with transaction(config.database_url, tenant, "ams-semantic-worker") as db:
        rows = db.execute(
            """SELECT m.*,r.actor_id, r.actor_service,r.actor_agent FROM memory_items m JOIN memory_revisions r
                 ON (r.tenant_id,r.memory_id,r.revision)=(m.tenant_id,m.id,m.revision)
               LEFT JOIN memory_embeddings e ON (e.tenant_id,e.memory_id,e.revision)=(m.tenant_id,m.id,m.revision)
                 AND e.model=%s
               WHERE m.tenant_id=%s AND m.status='active' AND
                 (m.expires_at IS NULL OR m.expires_at>now()) AND e.memory_id IS NULL
               ORDER BY m.updated_at DESC LIMIT 100""",
            (config.embedding_model, tenant),
        ).fetchall()
        for row in rows:
            actor = Identity(tenant, row["actor_id"], row["actor_service"], row["actor_agent"], frozenset())
            scope = memory.scope_of(row)
            try:
                scope_access(db, actor, scope, lock=True)
            except Error as exc:
                if exc.status in (403, 404):
                    continue
                raise
            if not memory.setting(db, actor, locked=True):
                continue
            memory.lock_scope(db, actor, scope)
            current = memory.lookup(db, actor, row["id"])
            if current["revision"] != row["revision"] or memory.visible(db, actor, current, utcnow()) is None:
                continue
            vector = embedding(config, row["content"])
            db.execute(
                "INSERT INTO memory_embeddings VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                (tenant, row["id"], row["revision"], config.embedding_model, vector),
            )
            return True
    return False
