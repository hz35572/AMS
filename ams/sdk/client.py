import asyncio
import logging
import random
import time
from dataclasses import dataclass
from urllib.parse import quote
from uuid import uuid4

import httpx

logger = logging.getLogger(__name__)


def fit_memory_context(context, budget, count_tokens, *, wrap=lambda text: text):
    if count_tokens is None or budget <= 0:
        return ""
    lines = [item["text"] for item in context["items"]]
    while lines:
        value = context["context_prefix"] + "\n".join(lines)
        tokens = count_tokens(wrap(value))
        if type(tokens) is not int or tokens < 0:
            raise ValueError("The model tokenizer must return a non-negative integer")
        if tokens <= budget:
            return value
        lines.pop()
    return ""


@dataclass
class MemoryClient:
    base_url: str
    token: str
    client: httpx.AsyncClient
    timeout: float = 0.8

    async def request(self, method, path, *, body=None, key=None, mutate=False, params=None):
        headers = {"Authorization": f"Bearer {self.token}", "X-Request-ID": uuid4().hex}
        if mutate:
            headers["Idempotency-Key"] = key or uuid4().hex
        deadline = time.monotonic() + self.timeout
        for attempt in range(3):
            remaining = deadline - time.monotonic()
            async with asyncio.timeout(max(0, remaining)):
                response = await self.client.request(
                    method, f"{self.base_url.rstrip('/')}{path}", headers=headers, json=body,
                    params=params, timeout=remaining,
                )
            if response.status_code not in (429, 503) or attempt == 2:
                response.raise_for_status()
                return response.json()["data"]
            delay = random.uniform(0.01, 0.04) * (attempt + 1)
            if time.monotonic() + delay >= deadline:
                response.raise_for_status()
            await asyncio.sleep(delay)
        raise RuntimeError("Unreachable request state")

    async def register(self, *, key=None, **fields):
        return await self.request("POST", "/sessions", body=fields, key=key, mutate=True)

    async def close(self, session_id, *, key=None):
        return await self.request("POST", f"/sessions/{quote(session_id, safe='')}/close", key=key, mutate=True)

    async def append(self, session_id, events, *, key=None):
        return await self.request("POST", "/events:batch", body={"session_id": session_id, "events": events},
                                  key=key, mutate=True)

    async def propose(self, *, key=None, **fields):
        return await self.request("POST", "/memories", body=fields, key=key, mutate=True)

    async def search(self, query, scopes, limit=8, **filters):
        return await self.request("POST", "/memories/search",
                                  body={"query": query, "scopes": scopes, "limit": limit, **filters})

    async def get(self, memory_id):
        return await self.request("GET", f"/memories/{quote(memory_id, safe='')}")

    async def feedback(self, memory_id, *, key=None, **fields):
        return await self.request("POST", f"/memories/{quote(memory_id, safe='')}/feedback",
                                  body=fields, key=key, mutate=True)

    async def delete(self, memory_id, *, key=None):
        return await self.request("DELETE", f"/memories/{quote(memory_id, safe='')}", key=key, mutate=True)

    async def build_context(self, session_id, query, scopes, budget=1800, **fields):
        return await self.request("POST", "/contexts/build", body={
            "session_id": session_id, "query": query, "scopes": scopes, "token_budget": budget, **fields,
        })

    async def memory_reference(self, session_id, query, scopes, budget, count_tokens, *,
                               available_tokens=None, wrap=lambda text: text):
        if available_tokens is not None:
            budget = min(budget, available_tokens)
        if count_tokens is None or budget <= 0:
            return ""
        try:
            context = await self.build_context(session_id, query, scopes, budget)
            return fit_memory_context(context, budget, count_tokens, wrap=wrap)
        except (httpx.HTTPError, TimeoutError, ValueError, TypeError, KeyError) as exc:
            logger.warning("AMS context degraded (%s)", type(exc).__name__)
            return ""
