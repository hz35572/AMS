import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import jwt
import psycopg
import pytest
from fastapi.testclient import TestClient

from ams.api import create_app
from ams.config import Config
from ams.db import migrate, transaction
from ams.semantic import index_one
from ams.storage import FileArchive
from ams.worker import process_one

PERMISSIONS = (
    "session:create session:close event:read event:write memory:read memory:write memory:explicit memory:audit "
    "memory:settings memory:feedback memory:delete context:read dream:run dream:read dream:publish memory:export"
)
PROJECT = {"type": "project", "id": "checkout"}


class Service:
    def __init__(self, client, config, tenant, admin):
        self.client = client
        self.config = config
        self.tenant = tenant
        self.admin = admin

    def call(self, method, path, body=None, *, user="alice", tenant=None, key=None, scopes=PERMISSIONS):
        now = datetime.now(UTC)
        token = jwt.encode({
            "sub": user, "tenant_id": tenant or self.tenant, "azp": "runtime", "agent_id": "agent",
            "aud": self.config.audience, "iss": self.config.issuer, "scope": scopes,
            "iat": now, "exp": now + timedelta(minutes=30),
        }, self.config.signing_key, algorithm="HS256")
        return self.client.request(method, "/v1" + path, json=body, headers={
            "Authorization": f"Bearer {token}", "Idempotency-Key": key or uuid4().hex,
        })

    def session(self, user="alice", **fields):
        return data(self.call("POST", "/sessions", fields, user=user))["session_id"]

    def events(self, session, events, **kwargs):
        return self.call("POST", "/events:batch", {"session_id": session, "events": events}, **kwargs)

    def preference(self, content, *, event_id="evt", session=None, tags=None, write=True, **fields):
        scope = {"type": "user", "id": "alice"}
        session = session or self.session()
        event = make_event(event_id, text=content, kind="confirmation", attestation={
            "kind": "user_confirmation", "scope": scope, "memory_type": "user_preference", "content": content,
        })
        data(self.events(session, [event]))
        ref = {"session_id": session, "event_id": event_id}
        body = {"scope": scope, "type": "user_preference", "content": content, "evidence": [ref],
                "tags": tags or [], **fields}
        return self.call("POST", "/memories", body) if write else body

    def drain(self, store=None):
        store = store or FileArchive(self.config.archive_dir)
        for _ in range(50):
            if not process_one(self.config, self.tenant, store):
                return
        raise AssertionError("Worker failed to drain")


def data(response, status=200):
    assert response.status_code == status, response.text
    return response.json()["data"]


def make_event(event_id, seq=1, text="A transcript event", **fields):
    return {"event_id": event_id, "seq": seq, "occurred_at": datetime.now(UTC).isoformat(),
            "role": "user", "kind": "message", "text": text, **fields}


@pytest.fixture(scope="session")
def databases():
    admin = os.getenv("AMS_TEST_MIGRATION_URL")
    runtime = os.getenv("AMS_TEST_DATABASE_URL")
    if not admin or not runtime:
        pytest.skip("Set AMS_TEST_MIGRATION_URL and AMS_TEST_DATABASE_URL for PostgreSQL integration tests")
    with pytest.MonkeyPatch.context() as env:
        env.setenv("AMS_MIGRATION_DATABASE_URL", admin)
        migrate()
    return admin, runtime


@pytest.fixture
def service(databases, tmp_path):
    admin, runtime = databases
    tenant = "tenant_" + uuid4().hex
    config = Config(database_url=runtime, signing_key="fixture-signing-key-long-enough-for-hmac",
                    digest_key="fixture-event-digest-key-long-enough-for-test", archive_dir=str(tmp_path),
                    dreaming=True, wiki=True, inline_bytes=1024)
    with psycopg.connect(admin) as db:
        db.execute("INSERT INTO tenants(id) VALUES (%s),(%s)", (tenant, tenant + "_other"))
        db.execute("INSERT INTO trusted_services VALUES (%s,'runtime',true,true)", (tenant,))
        for user in ("alice", "bob"):
            grants = ["read", "write", "feedback", "delete", "share_events", "dream", "dream_publish", "export"]
            db.execute(
                """INSERT INTO scope_grants (tenant_id,scope_type,scope_id,user_id,permissions)
                   VALUES (%s,'project','checkout',%s,%s)""", (tenant, user, grants),
            )
    with TestClient(create_app(config)) as client:
        yield Service(client, config, tenant, admin)


def test_cross_session_context_budget_isolation_and_rls(service):
    assert service.client.get("/readyz").status_code == 200
    note = data(service.preference("请用中文说明 integrationTest 的运行方法"))
    assert note["status"] == "active"
    scope = {"type": "user", "id": "alice"}
    new = service.session()
    request = {"session_id": new, "scopes": [scope], "query": "中文 integration_test", "token_budget": 200}
    context = data(service.call("POST", "/contexts/build", request))
    assert context["scope_versions"] == [{"type": "user", "id": "alice", "version": "mv_1"}]
    assert context["items"][0]["memory_id"] == note["memory_id"]
    assert context["estimated_tokens"] == len(context["context_text"].encode("utf-8")) <= 200
    assert data(service.call("POST", "/contexts/build", dict(request, token_budget=0)))["context_text"] == ""
    path = f'/memories/{note["memory_id"]}'
    assert service.call("GET", path, user="bob").status_code == 404
    assert service.call("GET", path, tenant=service.tenant + "_other").status_code == 404
    assert service.call("POST", "/memories/search", {"scopes": [scope]}, user="bob").status_code == 403
    with transaction(service.config.database_url, service.tenant + "_other", "alice") as db:
        assert db.execute("SELECT * FROM memory_items").fetchall() == []
    with psycopg.connect(service.config.database_url) as db:
        assert db.execute("SELECT * FROM memory_items").fetchall() == []


def test_react_agent_with_real_ams_service(service):
    pytest.importorskip("langgraph")
    pytest.importorskip("langchain_openai")
    import asyncio

    import httpx
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

    from ams.react_agent import ReactAgent
    from ams.sdk import MemoryClient

    class Model:
        def __init__(self):
            self.calls = []

        def bind_tools(self, tools):
            return self

        async def ainvoke(self, messages):
            self.calls.append(messages)
            if isinstance(messages[-1], HumanMessage):
                return AIMessage(content="", tool_calls=[{
                    "name": "memory_search", "args": {"query": messages[-1].content},
                    "id": "call_test", "type": "tool_call",
                }])
            assert isinstance(messages[-1], ToolMessage)
            return AIMessage(content=messages[-1].content)

    def token(permissions):
        now = datetime.now(UTC)
        return jwt.encode({
            "sub": "alice", "tenant_id": service.tenant, "azp": "runtime", "agent_id": "agent",
            "aud": service.config.audience, "iss": service.config.issuer, "scope": permissions,
            "iat": now, "exp": now + timedelta(minutes=30),
        }, service.config.signing_key, algorithm="HS256")

    async def scenario():
        transport = httpx.ASGITransport(app=service.client.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://ams.test") as http:
            sdk = MemoryClient("http://ams.test/v1", token(PERMISSIONS), http, timeout=10)
            model, trace = Model(), []
            agent = ReactAgent(sdk, "alice", model, trace=True, emit=trace.append)
            first = await agent.start()
            text = "解释集成测试时请使用中文并给出命令和预期结果"
            saved = await agent.remember(text)
            assert saved["status"] == "active"
            await agent.new()
            answer = await agent.chat("我的集成测试偏好是什么")
            assert saved["memory_id"] in answer
            assert any(saved["memory_id"] in line for line in trace if line.startswith("[AMS 自动召回]"))
            assert any(saved["memory_id"] in message.content for message in model.calls[0]
                       if isinstance(message, HumanMessage))
            assert data(service.call("GET", f"/sessions/{first}/events"))["items"][0]["kind"] == "confirmation"

            candidate = await sdk.propose(scope={"type": "user", "id": "alice"}, type="user_preference",
                                          content="unverified_unique_preference")
            assert candidate["status"] == "candidate"
            before = len(trace)
            no_match = await agent.chat("xyzzynonmatching20261123")
            assert candidate["memory_id"] not in no_match
            assert any("(无可用记忆)" in line for line in trace[before:])
            await agent.close()

            restricted = MemoryClient("http://ams.test/v1", token(PERMISSIONS.replace("memory:explicit", "")),
                                      http, timeout=10)
            denied = ReactAgent(restricted, "alice", Model())
            await denied.start()
            with pytest.raises(httpx.HTTPStatusError) as exc:
                await denied.remember("另一项偏好")
            assert exc.value.response.status_code == 403
            await denied.close()

    asyncio.run(scenario())


def test_batch_replay_conflict_and_close(service):
    session = service.session()
    one, two = make_event("a", 7), make_event("b", 2, "token password=abc123")
    assert data(service.events(session, [one, two], key="first"))["accepted"] == ["a", "b"]
    assert data(service.events(session, [one, two], key="first"))["accepted"] == ["a", "b"]
    assert data(service.events(session, [two, one]))["replayed"] == ["b", "a"]
    assert service.events(session, [one], key="first").json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"
    assert service.events(session, [make_event("new", 3), make_event("conflict", 2)]).status_code == 409
    page = data(service.call("GET", f"/sessions/{session}/events?limit=1"))
    assert page["next_after_seq"] == 2 and page["items"][0]["event_id"] == "b"
    assert service.call("GET", f"/sessions/{session}/events", user="bob").status_code == 404
    with transaction(service.config.database_url, service.tenant, "alice") as db:
        values = db.execute("SELECT seq,excerpt FROM session_events ORDER BY seq").fetchall()
        assert [event["seq"] for event in values] == [2, 7]
        assert "abc123" not in values[0]["excerpt"]
    data(service.call("POST", f"/sessions/{session}/close"))
    assert data(service.events(session, [one]))["replayed"] == ["a"]
    assert service.events(session, [make_event("fresh", 10)]).status_code == 409


def shared_decision(service, content="结算采用 OAuth2", *, private=False):
    session = service.session(project_id="checkout", audience="private" if private else "project")
    kind = "project_decision"
    event = make_event("decision", text=content, kind="confirmation" if not private else "message")
    if not private:
        event["attestation"] = {"kind": kind, "scope": PROJECT, "memory_type": kind, "content": content}
    data(service.events(session, [event]))
    return {"scope": PROJECT, "type": kind, "content": content,
            "tags": ["architecture"], "evidence": [{"session_id": session, "event_id": "decision"}]}


def test_shared_scope_evidence_revocation_and_candidate_privacy(service):
    assert service.call("POST", "/memories", shared_decision(service, private=True)).status_code == 422
    candidate = data(service.call("POST", "/memories", {"scope": PROJECT, "content": "Unverified",
                                                       "type": "project_decision"}))
    assert candidate["status"] == "candidate"
    assert service.call("GET", "/memories/" + candidate["memory_id"], user="bob").status_code == 404
    note = data(service.call("POST", "/memories", shared_decision(service)))
    assert note["status"] == "active"
    path = f'/memories/{note["memory_id"]}'
    assert service.call("GET", path, user="bob").status_code == 200
    with psycopg.connect(service.admin) as db:
        db.execute("DELETE FROM scope_grants WHERE tenant_id=%s AND user_id='bob'", (service.tenant,))
    assert service.call("GET", path, user="bob").status_code == 404
    assert service.call("POST", "/memories/search", {"scopes": [PROJECT]}, user="bob").status_code == 403


def test_concurrent_correction_history_deletion_and_tombstone(service):
    original = service.preference("Use spaces")
    note = data(original)
    correction = service.preference("Use tabs", write=False)
    path = "/memories/" + note["memory_id"]
    fields = {"action": "correct", "reason": "Preference changed", "expected_revision": 1,
              "corrected_content": correction["content"], "evidence": correction["evidence"]}
    with ThreadPoolExecutor(2) as pool:
        responses = list(pool.map(lambda _: service.call("POST", path + "/feedback", fields), range(2)))
    assert sorted(response.status_code for response in responses) == [200, 409]
    assert data(service.call("GET", path))["content"] == "Use tabs"
    old = data(service.call("GET", path + "/revisions/1"))
    assert old["content"] == "Use spaces"
    assert old["evidence"] != correction["evidence"]
    deletion = data(service.call("DELETE", path, key="delete-it"), 202)
    assert service.call("GET", path).status_code == 404
    search = data(service.call("POST", "/memories/search", {"scopes": [correction["scope"]]}))
    assert search["items"] == []
    assert service.call("POST", "/memories", correction).json()["error"]["code"] == "MEMORY_TOMBSTONED"
    assert data(service.call("DELETE", path, key="delete-it"), 202) == deletion
    service.drain()
    status = data(service.call("GET", "/memory-deletions/" + deletion["deletion_id"]))
    assert status["status"] == "completed"
    with transaction(service.config.database_url, service.tenant, "alice") as db:
        assert db.execute("SELECT content FROM memory_items").fetchone()["content"] == ""
        assert db.execute("SELECT snapshot FROM memory_revisions WHERE revision=1").fetchone()["snapshot"] == {}


def test_archive_retry_and_opt_out(service):
    note = data(service.preference("测试 " + "很长" * 200))
    assert note["status"] == "candidate"

    class FailingArchive(FileArchive):
        def put(self, key, text):
            raise OSError("simulated failure")

    assert process_one(service.config, service.tenant, FailingArchive(service.config.archive_dir))
    with psycopg.connect(service.admin) as db:
        job = db.execute("SELECT attempts FROM outbox WHERE tenant_id=%s AND kind='archive'",
                         (service.tenant,)).fetchone()
        assert job == (1,)
        db.execute("UPDATE outbox SET available_at=now()-interval '1 second' WHERE tenant_id=%s",
                   (service.tenant,))
    service.drain()
    assert data(service.call("GET", "/memories/" + note["memory_id"]))["status"] == "active"
    data(service.call("PUT", "/memory-settings", {"automatic_memory_enabled": False}))
    assert service.preference("Automatic memory is blocked").status_code == 403
    assert data(service.preference("Explicit memory still works", trigger="explicit_user",
                                   write_mode="verified_user_statement"))["status"] == "active"


def test_dream_cas_rollback_and_export_invalidation(service):
    body = shared_decision(service)
    request = {"scope": PROJECT, "reason": "Review checkout"}
    first = data(service.call("POST", "/dream-jobs", request), 202)["job_id"]
    service.drain()
    assert data(service.call("GET", "/dream-jobs/" + first))["status"] == "awaiting_review"
    data(service.call("POST", "/memories", body))
    assert service.call("POST", f"/dream-jobs/{first}/publish").status_code == 409
    shared_decision(service, "结算采用 JSON 日志")
    second = data(service.call("POST", "/dream-jobs", request), 202)["job_id"]
    service.drain()
    changes = data(service.call("GET", "/dream-jobs/" + second))["changes"]
    assert len(changes) == 1 and changes[0]["op"] == "create"
    data(service.call("POST", f"/dream-jobs/{second}/publish"))
    exported = data(service.call("POST", "/memory-exports", {"scope": PROJECT}), 202)["export_id"]
    service.drain()
    assert service.call("GET", f"/memory-exports/{exported}/download").status_code == 200
    wiki = data(service.call("GET", "/wiki/architecture?scope_type=project&scope_id=checkout"))
    assert "OAuth2" in wiki["markdown"]
    data(service.call("POST", f"/dream-jobs/{second}/rollback"))
    assert service.call("GET", f"/memory-exports/{exported}/download").status_code == 404
    assert data(service.call("GET", f"/memory-exports/{exported}"))["status"] == "invalidated"


def test_expired_evidence_is_hidden_before_cleanup(service):
    item = data(service.call("POST", "/memories", shared_decision(service)))
    with psycopg.connect(service.admin) as db:
        db.execute("UPDATE session_events SET expires_at=now()-interval '1 second' WHERE tenant_id=%s",
                   (service.tenant,))
    path = "/memories/" + item["memory_id"]
    assert service.call("GET", path).status_code == 404
    assert data(service.call("GET", path + "/revisions/1"))["unavailable_evidence_count"] == 1
    assert data(service.call("POST", "/memories/search", {"scopes": [PROJECT]}))["items"] == []
    assert data(service.call("GET", "/memories?scope_type=project&scope_id=checkout"))["items"] == []
    service.drain()
    with transaction(service.config.database_url, service.tenant, "alice") as db:
        assert db.execute("SELECT status FROM memory_items").fetchone()["status"] == "stale"


def test_tested_rule_requires_matching_controlled_results(service):
    session = service.session(project_id="checkout", audience="project")
    content = "集成测试需要 Redis"
    assertion = {
        "kind": "tool_verified", "scope": PROJECT, "memory_type": "tested_rule", "content": content,
        "version": "abc123", "environment": "integration", "comparison": "checkout-test",
        "comparison_result": "required",
    }
    with_redis = make_event("passes", 2, "Test passed with Redis", role="tool", kind="tool_result",
                            tool_name="pytest", attestation=dict(assertion, condition_present=True, outcome="pass"))
    mismatched = make_event("different", 1, "Test failed on another code version", role="tool", kind="tool_result",
                            tool_name="pytest", attestation=dict(
                                assertion, version="other", condition_present=False, outcome="fail"))
    without_redis = make_event("fails", 3, "Test failed with a Redis connection error", role="tool",
                              kind="tool_result", tool_name="pytest", attestation=dict(
                                  assertion, condition_present=False, outcome="fail"))
    data(service.events(session, [with_redis, mismatched, without_redis]))
    body = {"scope": PROJECT, "type": "tested_rule", "content": content}
    def evidence(*ids):
        return [{"session_id": session, "event_id": value} for value in ids]

    assert data(service.call("POST", "/memories", dict(body, evidence=evidence("passes", "different"))))[
        "status"
    ] == "candidate"
    note = data(service.call("POST", "/memories", dict(body, evidence=evidence("passes", "fails"))))
    assert note["status"] == "active"
    result = data(service.call("POST", "/memories/search", {"scopes": [PROJECT], "query": "集成测试 Redis"}))
    assert [item["memory_id"] for item in result["items"]] == [note["memory_id"]]


def test_hybrid_search_and_keyword_fallback(service, monkeypatch):
    import httpx

    note = data(service.preference("Review the receipt"))
    scope = {"type": "user", "id": "alice"}
    config = replace(service.config, vector=True, embedding_url="https://embedding.invalid/test",
                     embedding_model="fixture-v1")
    monkeypatch.setattr("ams.semantic.embedding", lambda config, text: [1.0, 0.0])
    assert index_one(config, service.tenant)
    with TestClient(create_app(config)) as client:
        connected = Service(client, config, service.tenant, service.admin)
        query = {"scopes": [scope], "query": "invoice", "search_mode": "hybrid"}
        result = data(connected.call("POST", "/memories/search", query))
        assert result["items"][0]["memory_id"] == note["memory_id"]

        def unavailable(*args):
            raise httpx.ConnectError("embedding is unavailable")

        monkeypatch.setattr("ams.semantic.embedding", unavailable)
        fallback = connected.call("POST", "/memories/search", dict(query, query="receipt"))
        assert data(fallback)["items"][0]["memory_id"] == note["memory_id"]
        assert fallback.json()["warnings"] == ["VECTOR_DEPENDENCY_UNAVAILABLE"]


def test_document_revocation_filters_memory_and_transcript(service):
    session = service.session(project_id="checkout", audience="project")
    content = "See timeout limits in docs/checkout.md"
    attestation = {"kind": "document_cited", "scope": PROJECT, "memory_type": "reference",
                   "content": content, "source_ref": "docs/checkout.md", "version": "commit1"}
    event = make_event("doc", text=content, role="tool", kind="document",
                       tool_name="docs", attestation=attestation)
    assert service.events(session, [event]).status_code == 422
    with psycopg.connect(service.admin) as db:
        db.execute("INSERT INTO document_sources VALUES (%s,'docs/checkout.md','commit1','project','checkout',true)",
                   (service.tenant,))
    data(service.events(session, [event]))
    note = data(service.call("POST", "/memories", {"scope": PROJECT, "type": "reference", "content": content,
                                                  "evidence": [{"session_id": session, "event_id": "doc"}]}))
    assert note["status"] == "active"
    with psycopg.connect(service.admin) as db:
        db.execute("UPDATE document_sources SET enabled=false WHERE tenant_id=%s", (service.tenant,))
    assert service.call("GET", "/memories/" + note["memory_id"]).status_code == 404
    transcript = data(service.call("GET", f"/sessions/{session}/events", user="bob"))
    assert transcript["items"][0]["text_excerpt"] is None
