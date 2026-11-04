"""Cross-encoder reranking via HF text-embeddings-inference `POST /rerank` (§2.4)."""

from typing import Protocol

import httpx

from notes_ai.core.config import Settings
from notes_ai.core.errors import ErrorCode, NotesAIError

MAX_BATCH = 32


class Reranker(Protocol):
    async def rerank(self, query: str, texts: list[str]) -> list[float]:
        """One relevance score per text, in input order."""
        ...


class TEIReranker:
    def __init__(
        self, url: str, *, timeout_s: float = 5.0, client: httpx.AsyncClient | None = None
    ):
        self.url = f"{url.rstrip('/')}/rerank"
        self._client = client or httpx.AsyncClient(timeout=timeout_s)

    @classmethod
    def from_settings(cls, settings: Settings) -> "TEIReranker":
        return cls(settings.rerank_url, timeout_s=settings.rerank_timeout.total_seconds())

    async def aclose(self) -> None:
        await self._client.aclose()

    async def rerank(self, query: str, texts: list[str]) -> list[float]:
        # TEI rejects requests over --max-client-batch-size (default 32) with 413. Cross-encoder
        # scores are per (query, text) pair, so batches can be merged as is.
        scores: list[float] = []
        for i in range(0, len(texts), MAX_BATCH):
            scores.extend(await self._rerank_batch(query, texts[i : i + MAX_BATCH]))
        return scores

    async def _rerank_batch(self, query: str, texts: list[str]) -> list[float]:
        try:
            resp = await self._client.post(
                self.url, json={"query": query, "texts": texts, "truncate": True}
            )
            resp.raise_for_status()
        except httpx.TimeoutException as exc:
            raise NotesAIError(ErrorCode.TIMEOUT, f"rerank timed out: {exc}") from exc
        except httpx.HTTPError as exc:
            raise NotesAIError(ErrorCode.UPSTREAM_UNAVAILABLE, f"reranker: {exc}") from exc
        scores = [0.0] * len(texts)
        for item in resp.json():
            scores[int(item["index"])] = float(item["score"])
        return scores
