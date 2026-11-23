CREATE TABLE dream_jobs (
    tenant_id text REFERENCES tenants(id),
    id text,
    scope_type text NOT NULL,
    scope_id text NOT NULL,
    user_id text NOT NULL,
    service_id text NOT NULL,
    agent_id text NOT NULL,
    parameters jsonb NOT NULL,
    state text NOT NULL CHECK (state IN ('queued','awaiting_review','published','failed','canceled','rejected')),
    base_version bigint NOT NULL,
    input_hash text,
    published_version bigint,
    rollback_version bigint,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id,id)
);

CREATE TABLE dream_changes (
    tenant_id text,
    job_id text,
    memory_id text,
    before_revision integer,
    published_revision integer,
    operation jsonb NOT NULL,
    PRIMARY KEY (tenant_id,job_id,memory_id),
    FOREIGN KEY (tenant_id,job_id) REFERENCES dream_jobs(tenant_id,id)
);
CREATE INDEX dream_changes_memory ON dream_changes (tenant_id,memory_id);

CREATE TABLE memory_exports (
    tenant_id text REFERENCES tenants(id),
    id text,
    scope_type text NOT NULL,
    scope_id text NOT NULL,
    user_id text NOT NULL,
    service_id text NOT NULL,
    agent_id text NOT NULL,
    format text NOT NULL CHECK (format IN ('markdown','json')),
    state text NOT NULL CHECK (state IN ('pending','completed','failed','invalidated')),
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id,id)
);

CREATE TABLE export_dependencies (
    tenant_id text,
    export_id text,
    memory_id text,
    revision integer NOT NULL,
    evidence jsonb NOT NULL,
    PRIMARY KEY (tenant_id,export_id,memory_id),
    FOREIGN KEY (tenant_id,export_id) REFERENCES memory_exports(tenant_id,id)
);
CREATE INDEX export_memory ON export_dependencies (tenant_id,memory_id);

CREATE TABLE memory_embeddings (
    tenant_id text,
    memory_id text,
    revision integer,
    model text,
    embedding real[] NOT NULL,
    PRIMARY KEY (tenant_id,memory_id,revision,model),
    FOREIGN KEY (tenant_id,memory_id,revision) REFERENCES memory_revisions(tenant_id,memory_id,revision)
);

DO $$
DECLARE name text;
BEGIN
    FOREACH name IN ARRAY ARRAY['dream_jobs','dream_changes','memory_exports','export_dependencies','memory_embeddings']
    LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', name);
        EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', name);
        EXECUTE format(
            'CREATE POLICY tenant_boundary ON %I USING (tenant_id = nullif(current_setting(''ams.tenant_id'', true), '''') AND nullif(current_setting(''ams.actor_id'', true), '''') IS NOT NULL)',
            name
        );
    END LOOP;
END $$;
