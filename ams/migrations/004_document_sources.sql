CREATE TABLE document_sources (
    tenant_id text REFERENCES tenants(id),
    source_ref text,
    version text,
    scope_type text CHECK (scope_type IN ('session','user','project','team')),
    scope_id text,
    enabled boolean NOT NULL DEFAULT true,
    PRIMARY KEY (tenant_id, source_ref, version, scope_type, scope_id)
);

ALTER TABLE document_sources ENABLE ROW LEVEL SECURITY;
ALTER TABLE document_sources FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON document_sources USING (
    tenant_id = nullif(current_setting('ams.tenant_id', true), '') AND
    nullif(current_setting('ams.actor_id', true), '') IS NOT NULL
);
