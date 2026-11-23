"""Run an end-to-end Agent integration against the local demo tenant."""

import asyncio
import os
from datetime import UTC, datetime, timedelta

import httpx
import jwt

from .sdk import MemoryClient, MemoryTools


async def scenario():
    user_scope = {"type": "user", "id": "demo-user"}
    now = datetime.now(UTC)
    token = jwt.encode({
        "sub": "demo-user", "tenant_id": "demo", "azp": "demo-runtime", "agent_id": "demo-agent",
        "iss": os.getenv("AMS_AUTH_ISSUER", "ams-dev"), "aud": os.getenv("AMS_AUTH_AUDIENCE", "ams"),
        "iat": now, "exp": now + timedelta(minutes=5),
        "scope": "session:create session:close event:write context:read memory:read memory:write",
    }, os.environ["AMS_AUTH_DEV_SECRET"], algorithm="HS256")
    async with httpx.AsyncClient() as http:
        sdk = MemoryClient(os.environ.get("AMS_DEMO_API_URL", "http://127.0.0.1:8080/v1"), token, http, timeout=3)
        session = (await sdk.register())["session_id"]
        text = "Whenever you explain integration tests, include the command and expected result."
        await sdk.append(session, [{
            "event_id": "confirmation", "seq": 1, "occurred_at": now.isoformat(), "role": "user",
            "kind": "confirmation", "text": text, "attestation": {
                "kind": "user_confirmation", "scope": user_scope, "memory_type": "user_preference",
                "content": text,
            },
        }])
        tools = MemoryTools(sdk, (user_scope,), user_scope)
        proposed = await tools.memory_propose(text, "user_preference",
                                               [{"session_id": session, "event_id": "confirmation"}])
        await sdk.close(session)
        next_session = (await sdk.register())["session_id"]
        reference = await sdk.memory_reference(
            next_session, "Explain integration tests", [user_scope], 500, lambda value: len(value.encode("utf-8")),
        )
        assert proposed["memory_id"] in reference, "The next session did not recall the saved preference"
        print(reference)
        await sdk.close(next_session)


if __name__ == "__main__":
    asyncio.run(scenario())
