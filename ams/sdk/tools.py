from dataclasses import dataclass

from .client import MemoryClient


@dataclass(frozen=True)
class MemoryTools:
    client: MemoryClient
    scopes: tuple[dict, ...]
    write_scope: dict

    async def memory_search(self, query: str, types: list[str] | None = None, limit: int = 8):
        """Search authorized memories and return their evidence references."""
        return await self.client.search(query, list(self.scopes), limit, types=types or [])

    async def memory_get(self, id: str):
        """Read the current visible revision of a memory."""
        return await self.client.get(id)

    async def memory_propose(self, content: str, type: str, evidence: list[dict]):
        """Propose a memory in the Runtime-selected scope for evidence validation."""
        return await self.client.propose(scope=self.write_scope, content=content, type=type, evidence=evidence,
                                         trigger="automatic", write_mode="propose")
