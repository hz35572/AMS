import asyncio

import httpx

from ams.sdk import MemoryClient, fit_memory_context


def test_target_model_budget_includes_wrapper():
    context = {"context_prefix": "history\n", "items": [{"text": "one"}, {"text": "two"}]}
    assert fit_memory_context(context, 13, len, wrap=lambda text: "[" + text + "]") == "history\none"
    assert fit_memory_context(context, 10, len, wrap=lambda text: "[" + text + "]") == ""
    assert fit_memory_context(context, 100, None) == ""


def test_retry_keeps_key_and_dependency_failure_degrades():
    def handler(request):
        requests.append(request)
        return httpx.Response(503)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = MemoryClient("https://ams.local/v1", "token", http)
            try:
                await client.register(key="retry-key")
            except httpx.HTTPStatusError:
                pass
            assert [req.headers["Idempotency-Key"] for req in requests] == ["retry-key"] * 3
            assert await client.memory_reference("s", "query", [], 500, len) == ""

    requests = []
    asyncio.run(scenario())
