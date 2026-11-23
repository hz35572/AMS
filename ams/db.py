import json
import os
from contextlib import contextmanager
from datetime import UTC, datetime
from importlib.resources import files
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb


def new_id(prefix):
    return f"{prefix}_{uuid4().hex}"


def json_data(value):
    return Jsonb(value, dumps=lambda data: json.dumps(
        data, ensure_ascii=False,
        default=lambda value: value.isoformat() if isinstance(value, datetime) else str(value),
    ))


@contextmanager
def transaction(dsn, tenant, actor, *, snapshot=False):
    with psycopg.connect(dsn, row_factory=dict_row, connect_timeout=3) as db:
        if snapshot:
            db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        db.execute("SELECT set_config('ams.tenant_id', %s, true), set_config('ams.actor_id', %s, true)",
                   (tenant, actor))
        db.execute("SET LOCAL statement_timeout = '10s'")
        yield db


def migrate():
    with psycopg.connect(os.environ["AMS_MIGRATION_DATABASE_URL"]) as db:
        db.execute("SELECT pg_advisory_xact_lock(1680047114)")
        db.execute("CREATE TABLE IF NOT EXISTS ams_schema_migrations (name text PRIMARY KEY)")
        applied = {row[0] for row in db.execute("SELECT name FROM ams_schema_migrations")}
        for path in sorted(files("ams").joinpath("migrations").iterdir(), key=lambda path: path.name):
            if path.name.endswith(".sql") and path.name not in applied:
                db.execute(path.read_text(encoding="utf-8"))
                db.execute("INSERT INTO ams_schema_migrations VALUES (%s)", (path.name,))
        runtime_password = os.getenv("AMS_RUNTIME_PASSWORD")
        if runtime_password:
            provision_runtime(db, runtime_password)


def provision_runtime(db, password):
    role = sql.Identifier("ams_runtime")
    db.execute(sql.SQL(
        "DO $$ BEGIN CREATE ROLE ams_runtime LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS; "
        "EXCEPTION WHEN duplicate_object THEN NULL; END $$"
    ))
    db.execute(sql.SQL("ALTER ROLE {} PASSWORD {}").format(role, sql.Literal(password)))
    db.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(role))
    db.execute(sql.SQL(
        "GRANT SELECT ON tenants,trusted_services,scope_grants,document_sources TO {}"
    ).format(role))
    db.execute(sql.SQL("GRANT UPDATE (lock_version) ON scope_grants TO {}").format(role))
    db.execute(sql.SQL("""
        GRANT SELECT,INSERT,UPDATE,DELETE ON sessions,session_events,pending_event_payloads,scope_heads,
            memory_items,memory_revisions,memory_evidence,memory_settings,memory_deletions,deleted_sources,
            outbox,idempotency,audit_log,dream_jobs,dream_changes,memory_exports,export_dependencies,
            memory_embeddings TO {}
    """).format(role))


def utcnow():
    return datetime.now(UTC)
