INSERT INTO tenants (id) VALUES ('demo') ON CONFLICT DO NOTHING;
INSERT INTO trusted_services (tenant_id,service_id,can_attest_user,can_attest_tool)
VALUES ('demo','demo-runtime',true,true) ON CONFLICT DO NOTHING;
INSERT INTO scope_grants (tenant_id,scope_type,scope_id,user_id,permissions)
VALUES ('demo','project','checkout','demo-user',
        ARRAY['read','write','feedback','delete','share_events','dream','dream_publish','export'])
ON CONFLICT DO NOTHING;
