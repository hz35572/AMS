import hashlib
import html
import json
import re
from collections import defaultdict

from .db import json_data, new_id, utcnow
from .dreaming import job_identity
from .events import enqueue
from .memory import public_item, scope_of, scope_params, visible
from .security import Error, missing, normalized, scope_access

EXPORT_LIMIT = 2000


def topic_slug(topic):
    label = re.sub(r"[^a-z0-9]+", "-", normalized(topic)).strip("-")
    return label[:70] if label else "topic-" + hashlib.sha256(normalized(topic).encode()).hexdigest()[:16]


def markdown_text(value):
    return re.sub(r"([\\`*_{}\[\]()#+.!|~-])", r"\\\1", html.escape(" ".join(value.split())))


def active_items(db, actor, scope, now, *, limit=EXPORT_LIMIT):
    rows = db.execute(
        """SELECT * FROM memory_items WHERE tenant_id=%s AND scope_type=%s AND scope_id=%s
           AND status='active' ORDER BY salience DESC,updated_at DESC,id LIMIT %s""",
        (*scope_params(actor, scope), limit + 1),
    ).fetchall()
    if len(rows) > limit and limit == EXPORT_LIMIT:
        raise Error(429, "RATE_LIMITED", "Scope exceeds the current export batch size")
    for row in rows[:limit]:
        evidence = visible(db, actor, row, now)
        if evidence is not None:
            yield public_item(row, evidence)


def topics(db, actor, scope, now):
    pages = defaultdict(list)
    for item in active_items(db, actor, scope, now, limit=300):
        if item["type"] in ("hypothesis", "episodic_summary"):
            continue
        for tag in item["tags"] or [item["type"]]:
            pages[topic_slug(tag)].append((tag, item))
    return pages


def wiki(db, actor, scope, slug, now):
    scope_access(db, actor, scope)
    pages = topics(db, actor, scope, now)
    records = pages.get(slug)
    if not records:
        raise missing()
    title = records[0][0]
    entries = {item["memory_id"]: item for _tag, item in records}
    links = [other for other in pages if other != slug and any(
        item["memory_id"] in entries for _tag, item in pages[other]
    )]
    content = [f"# {markdown_text(title)}", ""]
    content.extend(f'- {markdown_text(item["content"])} [{item["memory_id"]} rev.{item["revision"]}]'
                   for item in entries.values())
    return {"slug": slug, "title": title, "markdown": "\n".join(content),
            "scope": scope.model_dump(), "links": links[:20],
            "items": list(entries.values())}


def index_items(db, actor, scopes, now):
    result = []
    for scope in scopes:
        pages = topics(db, actor, scope, now)
        if pages:
            links = [f"/v1/wiki/{slug}?scope_type={scope.type}&scope_id={scope.id}" for slug in list(pages)[:5]]
            result.append({"kind": "wiki_index", "text": "- Wiki: " + ", ".join(links), "evidence": []})
    return result


def request_export(db, actor, body):
    export_id = new_id("export")
    db.execute(
        """INSERT INTO memory_exports (tenant_id,id,scope_type,scope_id,user_id,service_id,agent_id,format,state)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'pending')""",
        (actor.tenant, export_id, body.scope.type, body.scope.id, actor.user, actor.service, actor.agent, body.format),
    )
    enqueue(db, actor.tenant, "export", export_id)
    return {"export_id": export_id, "status": "pending"}


def generate_export(db, row):
    actor = job_identity(row)
    scope = scope_of(row)
    scope_access(db, actor, scope, "export", lock=True)
    for item in active_items(db, actor, scope, utcnow()):
        db.execute("INSERT INTO export_dependencies VALUES (%s,%s,%s,%s,%s)",
                   (actor.tenant, row["id"], item["memory_id"], item["revision"], json_data(item["evidence"])))
    db.execute("UPDATE memory_exports SET state='completed' WHERE tenant_id=%s AND id=%s",
               (actor.tenant, row["id"]))


def own_export(db, actor, export_id):
    row = db.execute("SELECT * FROM memory_exports WHERE tenant_id=%s AND id=%s AND user_id=%s",
                     (actor.tenant, export_id, actor.user)).fetchone()
    if not row:
        raise missing()
    scope_access(db, actor, scope_of(row), "export", direct=True)
    return row


def export_items(db, actor, row, now):
    if row["state"] != "completed":
        return []
    dependencies = db.execute(
        """SELECT m.*,d.revision AS export_revision,d.evidence AS export_evidence
           FROM export_dependencies d JOIN memory_items m ON (m.tenant_id,m.id)=(d.tenant_id,d.memory_id)
           WHERE d.tenant_id=%s AND d.export_id=%s ORDER BY m.id""",
        (actor.tenant, row["id"]),
    )
    result = []
    for item in dependencies:
        if item["revision"] != item["export_revision"]:
            return None
        evidence = visible(db, actor, item, now)
        if evidence is None:
            return None
        data = public_item(item, evidence)
        if data["evidence"] != item["export_evidence"]:
            return None
        result.append(data)
    return result


def render_export(row, items):
    if row["format"] == "json":
        return json.dumps(items, ensure_ascii=False, default=str, indent=2) + "\n", "application/json", "json"
    lines = ["# AMS memory export", ""]
    lines.extend(f'- [{item["memory_id"]} rev.{item["revision"]}] {markdown_text(item["content"])}' for item in items)
    return "\n".join(lines) + "\n", "text/markdown", "md"
