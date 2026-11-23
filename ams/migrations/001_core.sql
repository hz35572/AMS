CREATE TABLE tenants (
    id text PRIMARY KEY,
    retention_days integer CHECK (retention_days > 0)
);

CREATE TABLE trusted_services (
    tenant_id text REFERENCES tenants(id),
    service_id text,
    can_attest_user boolean NOT NULL DEFAULT false,
    can_attest_tool boolean NOT NULL DEFAULT false,
    PRIMARY KEY (tenant_id, service_id)
);

CREATE TABLE scope_grants (
    tenant_id text REFERENCES tenants(id),
    scope_type text CHECK (scope_type IN ('project', 'team')),
    scope_id text,
    user_id text,
    permissions text[] NOT NULL,
    PRIMARY KEY (tenant_id, scope_type, scope_id, user_id)
);

CREATE TABLE sessions (
    tenant_id text REFERENCES tenants(id),
    id text,
    user_id text NOT NULL,
    service_id text NOT NULL,
    agent_id text NOT NULL,
    project_id text,
    team_id text,
    audience text NOT NULL CHECK (audience IN ('private', 'project', 'team')),
    started_at timestamptz NOT NULL DEFAULT now(),
    ended_at timestamptz,
    PRIMARY KEY (tenant_id, id)
);

CREATE TABLE session_events (
    tenant_id text,
    session_id text,
    id text,
    seq bigint NOT NULL,
    occurred_at timestamptz NOT NULL,
    expires_at timestamptz NOT NULL,
    role text NOT NULL,
    kind text NOT NULL,
    excerpt text,
    request_digest text NOT NULL,
    content_hash text,
    storage_state text NOT NULL CHECK (storage_state IN ('inline','pending_archive','archived','expired')),
    object_key text,
    author_id text,
    tool_name text,
    attestation jsonb,
    PRIMARY KEY (tenant_id, session_id, id),
    UNIQUE (tenant_id, session_id, seq),
    FOREIGN KEY (tenant_id, session_id) REFERENCES sessions(tenant_id, id)
);
CREATE INDEX event_expiry ON session_events (tenant_id, expires_at)
    WHERE storage_state <> 'expired';

CREATE TABLE pending_event_payloads (
    tenant_id text,
    session_id text,
    event_id text,
    payload text NOT NULL,
    PRIMARY KEY (tenant_id, session_id, event_id),
    FOREIGN KEY (tenant_id, session_id, event_id) REFERENCES session_events(tenant_id, session_id, id)
);

CREATE TABLE scope_heads (
    tenant_id text REFERENCES tenants(id),
    scope_type text NOT NULL CHECK (scope_type IN ('session','user','project','team')),
    scope_id text NOT NULL,
    version bigint NOT NULL DEFAULT 0,
    PRIMARY KEY (tenant_id, scope_type, scope_id)
);

CREATE TABLE memory_items (
    tenant_id text,
    id text,
    scope_type text NOT NULL,
    scope_id text NOT NULL,
    memory_type text NOT NULL,
    subject text,
    predicate text,
    object_value text,
    fact_key text NOT NULL,
    content text NOT NULL,
    tags text[] NOT NULL,
    status text NOT NULL CHECK (status IN ('candidate','active','rejected','stale','superseded','archived','deleted')),
    confidence real NOT NULL CHECK (confidence BETWEEN 0 AND 1),
    salience real NOT NULL CHECK (salience BETWEEN 0 AND 1),
    source_type text NOT NULL,
    valid_from timestamptz NOT NULL,
    expires_at timestamptz,
    revision integer NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    search_terms text NOT NULL,
    search_text tsvector GENERATED ALWAYS AS (to_tsvector('simple', search_terms)) STORED,
    PRIMARY KEY (tenant_id, id),
    FOREIGN KEY (tenant_id, scope_type, scope_id) REFERENCES scope_heads(tenant_id, scope_type, scope_id)
);
CREATE INDEX memory_scope ON memory_items (tenant_id, scope_type, scope_id, status, id);
CREATE INDEX memory_facts ON memory_items (tenant_id, scope_type, scope_id, fact_key);
CREATE INDEX memory_lexical ON memory_items USING gin (search_text) WHERE status = 'active';

CREATE TABLE memory_revisions (
    tenant_id text,
    memory_id text,
    revision integer,
    snapshot jsonb NOT NULL,
    reason text NOT NULL,
    actor_id text NOT NULL,
    actor_service text NOT NULL,
    actor_agent text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, memory_id, revision),
    FOREIGN KEY (tenant_id, memory_id) REFERENCES memory_items(tenant_id, id)
);

CREATE TABLE memory_evidence (
    tenant_id text,
    memory_id text,
    revision integer,
    session_id text,
    event_id text,
    content_hash text NOT NULL,
    PRIMARY KEY (tenant_id, memory_id, revision, session_id, event_id),
    FOREIGN KEY (tenant_id, memory_id, revision) REFERENCES memory_revisions(tenant_id, memory_id, revision),
    FOREIGN KEY (tenant_id, session_id, event_id) REFERENCES session_events(tenant_id, session_id, id)
);
CREATE INDEX evidence_event ON memory_evidence (tenant_id, session_id, event_id);

CREATE TABLE memory_settings (
    tenant_id text REFERENCES tenants(id),
    user_id text,
    automatic_memory_enabled boolean NOT NULL DEFAULT true,
    PRIMARY KEY (tenant_id, user_id)
);

CREATE TABLE memory_deletions (
    tenant_id text,
    id text,
    memory_id text NOT NULL,
    requested_by text NOT NULL,
    scope_type text NOT NULL,
    scope_id text NOT NULL,
    fact_keys text[] NOT NULL,
    status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','completed','failed')),
    created_at timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz,
    PRIMARY KEY (tenant_id, id),
    UNIQUE (tenant_id, memory_id),
    FOREIGN KEY (tenant_id, memory_id) REFERENCES memory_items(tenant_id, id)
);
CREATE INDEX tombstone_scope ON memory_deletions (tenant_id, scope_type, scope_id);
CREATE INDEX tombstone_facts ON memory_deletions USING gin (fact_keys);

CREATE TABLE deleted_sources (
    tenant_id text,
    deletion_id text,
    session_id text,
    event_id text,
    PRIMARY KEY (tenant_id, deletion_id, session_id, event_id),
    FOREIGN KEY (tenant_id, deletion_id) REFERENCES memory_deletions(tenant_id, id)
);
CREATE INDEX deleted_sources_event ON deleted_sources (tenant_id, session_id, event_id);

CREATE TABLE outbox (
    tenant_id text REFERENCES tenants(id),
    id text,
    kind text NOT NULL,
    resource_id text NOT NULL,
    session_id text,
    created_at timestamptz NOT NULL DEFAULT now(),
    available_at timestamptz NOT NULL DEFAULT now(),
    attempts integer NOT NULL DEFAULT 0,
    finished_at timestamptz,
    PRIMARY KEY (tenant_id, id)
);
CREATE INDEX outbox_pending ON outbox (tenant_id, available_at, id) WHERE finished_at IS NULL;

CREATE TABLE idempotency (
    tenant_id text REFERENCES tenants(id),
    user_id text,
    service_id text,
    agent_id text,
    operation text,
    target text,
    key text,
    request_digest text NOT NULL,
    result jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, user_id, service_id, agent_id, operation, target, key)
);

CREATE TABLE audit_log (
    tenant_id text REFERENCES tenants(id),
    id text,
    request_id text NOT NULL,
    user_id text NOT NULL,
    service_id text NOT NULL,
    operation text NOT NULL,
    resource_id text NOT NULL,
    details jsonb NOT NULL DEFAULT '{}',
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, id)
);

DO $$
DECLARE name text;
BEGIN
    FOREACH name IN ARRAY ARRAY[
        'trusted_services','scope_grants','sessions','session_events','pending_event_payloads',
        'scope_heads','memory_items','memory_revisions','memory_evidence','memory_settings',
        'memory_deletions','deleted_sources','outbox','idempotency','audit_log'
    ] LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', name);
        EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', name);
        EXECUTE format(
            'CREATE POLICY tenant_boundary ON %I USING (tenant_id = nullif(current_setting(''ams.tenant_id'', true), '''') AND nullif(current_setting(''ams.actor_id'', true), '''') IS NOT NULL)',
            name
        );
    END LOOP;
END $$;

ALTER TABLE tenants ENABLE ROW LEVEL SECURITY;
ALTER TABLE tenants FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON tenants USING (
    id = nullif(current_setting('ams.tenant_id', true), '') AND
    nullif(current_setting('ams.actor_id', true), '') IS NOT NULL
);
