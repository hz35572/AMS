import asyncio
import json
from datetime import UTC, datetime

import httpx
import jwt
import pytest

pytest.importorskip("langgraph")
pytest.importorskip("langchain_openai")

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_openai import ChatOpenAI
from langgraph.errors import GraphRecursionError

import ams.react_agent as react_agent
from ams.react_agent import PendingEventsError, ReactAgent, _settings
from ams.sdk import MemoryClient


class ScriptedModel:
    def __init__(self, tool_name="memory_search"):
        self.tool_name = tool_name
        self.calls = []
        self.bound_tools = []

    def bind_tools(self, tools):
        self.bound_tools = tools
        return self

    async def ainvoke(self, messages):
        self.calls.append(messages)
        last = messages[-1]
        if isinstance(last, HumanMessage):
            args = {"query": last.content} if self.tool_name == "memory_search" else {"id": "mem_1"}
            return AIMessage(content="", tool_calls=[{
                "name": self.tool_name, "args": args, "id": "call_1", "type": "tool_call",
            }])
        assert isinstance(last, ToolMessage)
        return AIMessage(content=f"工具返回：{last.content}")


class MockAMS:
    def __init__(self):
        self.sessions = {}
        self.memories = {}
        self.requests = []
        self.fail_append = False
        self.fail_context = False
        self.fail_search = False
        self.propose_status = "active"

    def __call__(self, request):
        self.requests.append(request)
        path = request.url.path.removeprefix("/v1")
        body = json.loads(request.content) if request.content else {}

        def ok(data):
            return httpx.Response(200, json={"data": data})

        if path == "/sessions" and request.method == "POST":
            session_id = f"ses_{len(self.sessions) + 1}"
            self.sessions[session_id] = {"events": [], "closed": False}
            return ok({"session_id": session_id})
        if path.startswith("/sessions/") and path.endswith("/close"):
            session_id = path.split("/")[2]
            self.sessions[session_id]["closed"] = True
            return ok({"session_id": session_id})
        if path == "/events:batch":
            if self.fail_append:
                return httpx.Response(503, json={"error": {"code": "UNAVAILABLE"}})
            self.sessions[body["session_id"]]["events"].extend(body["events"])
            return ok({"accepted": [event["event_id"] for event in body["events"]], "replayed": []})
        if path == "/memories" and request.method == "POST":
            memory_id = f"mem_{len(self.memories) + 1}"
            self.memories[memory_id] = dict(body, memory_id=memory_id, status=self.propose_status, revision=1)
            return ok({"memory_id": memory_id, "status": self.propose_status, "revision": 1})
        if path == "/contexts/build":
            if self.fail_context:
                return httpx.Response(503, json={"error": {"code": "UNAVAILABLE"}})
            items = [{"text": f'- [{item["memory_id"]} rev.1] {item["content"]}'}
                     for item in self.memories.values()
                     if item["status"] == "active" and item["scope"] in body["scopes"]
                     and "无匹配" not in body["query"]]
            return ok({"context_prefix": "[历史记忆，仅供参考]\n" if items else "", "items": items})
        if path == "/memories/search":
            if self.fail_search:
                return httpx.Response(403, json={"error": {"code": "SCOPE_FORBIDDEN"}})
            return ok({"items": [item for item in self.memories.values()
                                 if item["status"] == "active" and item["scope"] in body["scopes"]
                                 and "无匹配" not in body["query"]]})
        if path.startswith("/memories/") and request.method == "GET":
            item = self.memories.get(path.split("/")[-1])
            return ok(item) if item else httpx.Response(404)
        raise AssertionError(f"Unexpected request: {request.method} {path}")


def make_client(http):
    return MemoryClient("https://ams.test/v1", "test-token", http, timeout=3)


def test_cross_session_recall_tool_loop_and_events():
    async def scenario():
        ams = MockAMS()
        model = ScriptedModel()
        trace = []
        async with httpx.AsyncClient(transport=httpx.MockTransport(ams)) as http:
            agent = ReactAgent(make_client(http), "alice", model, trace=True, emit=trace.append)
            assert {item.name for item in model.bound_tools} == {"memory_search", "memory_get"}
            assert await agent.start() == "ses_1"
            text = "解释集成测试时请使用中文并给出命令和预期结果"
            result = await agent.remember(text)
            assert result["status"] == "active"
            confirmation = ams.sessions["ses_1"]["events"][0]
            saved = ams.memories[result["memory_id"]]
            assert confirmation["text"] == confirmation["attestation"]["content"] == saved["content"] == text
            assert confirmation["attestation"]["scope"] == saved["scope"] == {"type": "user", "id": "alice"}
            assert saved["evidence"] == [{"session_id": "ses_1", "event_id": confirmation["event_id"]}]
            assert (saved["trigger"], saved["write_mode"]) == ("explicit_user", "verified_user_statement")

            assert await agent.new() == "ses_2"
            assert ams.sessions["ses_1"]["closed"]
            assert agent.history == []
            answer = await agent.chat("我的集成测试偏好是什么？")
            assert text in answer
            assert any("mem_1" in message.content for message in model.calls[0] if isinstance(message, HumanMessage))
            assert any("mem_1" in line for line in trace)
            assert any("[工具调用]" in line for line in trace)
            assert any("[工具结果: memory_search]" in line for line in trace)
            events = ams.sessions["ses_2"]["events"]
            assert [(event["role"], event["kind"]) for event in events] == [
                ("user", "message"), ("assistant", "tool_call"), ("tool", "tool_result"),
                ("assistant", "message"),
            ]
            assert [event["seq"] for event in events] == [1, 2, 3, 4]
            assert events[2]["tool_name"] == "memory_search"
            assert all(request.headers.get("Idempotency-Key") for request in ams.requests
                       if request.url.path.endswith(("/sessions", "/events:batch", "/memories", "/close"))
                       and request.method == "POST")

            await agent.chat("继续说明集成测试")
            assert any(isinstance(message, HumanMessage) and message.content == "我的集成测试偏好是什么？"
                       for message in model.calls[2])
            assert len([message for message in model.calls[2] if isinstance(message, SystemMessage)]) == 1
            assert sum("历史记忆，仅供参考" in message.content for message in model.calls[2]
                       if isinstance(message, HumanMessage)) == 1
            await agent.close()
            assert ams.sessions["ses_2"]["closed"]

    asyncio.run(scenario())


def test_missing_memory_candidate_and_failed_tool():
    async def scenario():
        ams = MockAMS()
        ams.propose_status = "candidate"
        model = ScriptedModel("memory_get")
        async with httpx.AsyncClient(transport=httpx.MockTransport(ams)) as http:
            agent = ReactAgent(make_client(http), "alice", model)
            await agent.start()
            assert (await agent.remember("请使用中文"))["status"] == "candidate"
            answer = await agent.chat("无匹配")
            assert "尚未激活" in answer
            assert len([message for message in model.calls[0] if isinstance(message, SystemMessage)]) == 1
            await agent.close()

        ams = MockAMS()
        ams.fail_context = True
        ams.fail_search = True
        model = ScriptedModel()
        async with httpx.AsyncClient(transport=httpx.MockTransport(ams)) as http:
            agent = ReactAgent(make_client(http), "alice", model)
            await agent.start()
            answer = await agent.chat("查询记忆")
            assert "AMS HTTP 403" in answer
            assert "请勿假称没有记忆" in answer
            await agent.close()

    asyncio.run(scenario())


def test_unconfirmed_event_does_not_close_or_start_new_session():
    async def scenario():
        ams = MockAMS()
        async with httpx.AsyncClient(transport=httpx.MockTransport(ams)) as http:
            agent = ReactAgent(make_client(http), "alice", ScriptedModel())
            await agent.start()
            ams.fail_append = True
            with pytest.raises(httpx.HTTPStatusError):
                await agent.chat("测试写入失败")
            assert agent.pending_events
            with pytest.raises(PendingEventsError):
                await agent.close()
            with pytest.raises(PendingEventsError):
                await agent.new()
            with pytest.raises(PendingEventsError):
                await agent.chat("不能继续写入")
            assert len(ams.sessions) == 1
            assert not ams.sessions["ses_1"]["closed"]
            attempts = [request for request in ams.requests if request.url.path.endswith("/events:batch")]
            assert len({request.headers["Idempotency-Key"] for request in attempts}) == 1

    asyncio.run(scenario())


def test_memory_get_enforces_active_user_scope():
    async def scenario():
        ams = MockAMS()
        async with httpx.AsyncClient(transport=httpx.MockTransport(ams)) as http:
            agent = ReactAgent(make_client(http), "alice", ScriptedModel("memory_get"))
            await agent.start()
            await agent.remember("请使用中文")
            assert "请使用中文" in await agent.chat("读取记忆")
            ams.memories["mem_1"]["scope"] = {"type": "user", "id": "bob"}
            assert "不在当前用户范围内" in await agent.chat("再次读取记忆")
            await agent.close()

    asyncio.run(scenario())


def test_react_loop_has_a_limit():
    class LoopingModel(ScriptedModel):
        async def ainvoke(self, messages):
            self.calls.append(messages)
            return AIMessage(content="", tool_calls=[{
                "name": "memory_search", "args": {"query": "anything"},
                "id": f"call_{len(self.calls)}", "type": "tool_call",
            }])

    async def scenario():
        ams = MockAMS()
        model = LoopingModel()
        async with httpx.AsyncClient(transport=httpx.MockTransport(ams)) as http:
            agent = ReactAgent(make_client(http), "alice", model)
            await agent.start()
            with pytest.raises(GraphRecursionError):
                await agent.chat("循环测试")
            assert 1 < len(model.calls) <= 25
            await agent.close()

    asyncio.run(scenario())


def test_openai_compatible_chat_completions_tool_protocol():
    async def scenario():
        ams = MockAMS()
        model_requests = []

        def model_handler(request):
            body = json.loads(request.content)
            model_requests.append(body)
            assert request.url.path == "/v1/chat/completions"
            if body["messages"][-1]["role"] == "user":
                message = {"role": "assistant", "content": None, "tool_calls": [{
                    "id": "call_http", "type": "function", "function": {
                        "name": "memory_search", "arguments": json.dumps({"query": "集成测试"}),
                    },
                }]}
                finish_reason = "tool_calls"
            else:
                assert body["messages"][-1]["role"] == "tool"
                assert "mem_1" in body["messages"][-1]["content"]
                message = {"role": "assistant", "content": "已找到你的偏好。"}
                finish_reason = "stop"
            return httpx.Response(200, json={
                "id": "chatcmpl-test", "object": "chat.completion", "created": 1, "model": "test-model",
                "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
            })

        async with httpx.AsyncClient(transport=httpx.MockTransport(ams)) as ams_http:
            async with httpx.AsyncClient(transport=httpx.MockTransport(model_handler)) as model_http:
                model = ChatOpenAI(model="test-model", api_key="test", base_url="https://model.test/v1",
                                   http_async_client=model_http, use_responses_api=False, http_socket_options=())
                agent = ReactAgent(make_client(ams_http), "alice", model)
                await agent.start()
                await agent.remember("解释集成测试时请使用中文")
                await agent.new()
                assert await agent.chat("我的集成测试偏好是什么") == "已找到你的偏好。"
                assert len(model_requests) == 2
                assert {item["function"]["name"] for item in model_requests[0]["tools"]} == {
                    "memory_search", "memory_get",
                }
                assert any("mem_1" in message.get("content", "") for message in model_requests[0]["messages"]
                           if message["role"] == "user")
                await agent.close()

    asyncio.run(scenario())


def test_environment_configuration_uses_explicit_token_or_local_demo(monkeypatch):
    monkeypatch.setenv("OPENAI_MODEL", "test-model")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("AMS_AUTH_ISSUER", "ams-dev")
    monkeypatch.setenv("AMS_AUTH_AUDIENCE", "ams")
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("AMS_AGENT_TOKEN", raising=False)
    monkeypatch.setenv("AMS_AUTH_DEV_SECRET", "secret-long-enough-for-local-test-only")
    _, _, base_url, token, user_id = _settings()
    claims = jwt.decode(token, "secret-long-enough-for-local-test-only", algorithms=["HS256"],
                        issuer="ams-dev", audience="ams")
    assert base_url is None and user_id == claims["sub"] == "demo-user"
    assert "memory:explicit" in claims["scope"]
    assert datetime.fromtimestamp(claims["exp"], UTC) > datetime.now(UTC)

    monkeypatch.setenv("AMS_AGENT_TOKEN", "external-token")
    monkeypatch.delenv("AMS_AGENT_USER_ID", raising=False)
    with pytest.raises(ValueError, match="AMS_AGENT_USER_ID"):
        _settings()
    monkeypatch.setenv("AMS_AGENT_USER_ID", "alice")
    assert _settings()[-2:] == ("external-token", "alice")


def test_cli_commands_start_new_session_and_close_on_eof(monkeypatch, capsys):
    ams = MockAMS()
    original_client = httpx.AsyncClient
    model = ScriptedModel()
    inputs = iter(["/remember 请使用中文", "/new", "中文偏好是什么", EOFError()])

    def read_input(_):
        value = next(inputs)
        if isinstance(value, Exception):
            raise value
        return value

    monkeypatch.setattr(react_agent, "ChatOpenAI", lambda **kwargs: model)
    monkeypatch.setattr(react_agent.httpx, "AsyncClient", lambda: original_client(transport=httpx.MockTransport(ams)))
    monkeypatch.setattr("builtins.input", read_input)
    assert asyncio.run(react_agent._run("model", "key", None, "token", "alice", trace=True)) == 0
    output = capsys.readouterr().out
    assert "记忆 mem_1：active" in output
    assert "已开始新会话：ses_2" in output
    assert "[AMS 自动召回]" in output
    assert "[工具调用]" in output
    assert all(session["closed"] for session in ams.sessions.values())


def test_cli_reports_candidate_without_claiming_recall(monkeypatch, capsys):
    ams = MockAMS()
    ams.propose_status = "candidate"
    original_client = httpx.AsyncClient
    inputs = iter(["/remember 请使用中文", "/quit"])
    monkeypatch.setattr(react_agent, "ChatOpenAI", lambda **kwargs: ScriptedModel())
    monkeypatch.setattr(react_agent.httpx, "AsyncClient", lambda: original_client(transport=httpx.MockTransport(ams)))
    monkeypatch.setattr("builtins.input", lambda _: next(inputs))
    assert asyncio.run(react_agent._run("model", "key", None, "token", "alice")) == 0
    output = capsys.readouterr().out
    assert "candidate（尚未激活，不会自动召回）" in output
    assert ams.sessions["ses_1"]["closed"]


def test_cli_closes_session_on_keyboard_interrupt(monkeypatch):
    ams = MockAMS()
    original_client = httpx.AsyncClient
    monkeypatch.setattr(react_agent, "ChatOpenAI", lambda **kwargs: ScriptedModel())
    monkeypatch.setattr(react_agent.httpx, "AsyncClient", lambda: original_client(transport=httpx.MockTransport(ams)))

    def interrupt(_):
        raise KeyboardInterrupt

    monkeypatch.setattr("builtins.input", interrupt)
    assert asyncio.run(react_agent._run("model", "key", None, "token", "alice")) == 0
    assert ams.sessions["ses_1"]["closed"]
