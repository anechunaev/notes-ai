"""Embedding client (Ollama `/api/embed`), shared by ingestion and query-time retrieval."""

from collections import OrderedDict
from typing import Protocol

import httpx

from notes_ai.core.config import Settings
from notes_ai.core.errors import ErrorCode, NotesAIError


def vector_literal(vec: list[float]) -> str:
    """pgvector text form, bound as a string and cast with `CAST(:v AS vector)`."""
    return "[" + ",".join(repr(float(x)) for x in vec) + "]"


class Embedder(Protocol):
    model: str

    async def embed(self, texts: list[str]) -> list[list[float]]: ...


class OllamaEmbedder:
    def __init__(
        self,
        base_url: str,
        model: str,
        dim: int,
        *,
        batch_size: int = 32,
        timeout_s: float = 30.0,
        client: httpx.AsyncClient | None = None,
    ):
        self.url = f"{base_url.rstrip('/')}/api/embed"
        self.model = model
        self.dim = dim
        self.batch_size = batch_size
        self._client = client or httpx.AsyncClient(timeout=timeout_s)

    @classmethod
    def from_settings(cls, settings: Settings) -> "OllamaEmbedder":
        return cls(
            settings.embed_base_url or settings.llm_base_url,
            settings.embed_model,
            settings.embed_dim,
            batch_size=settings.embed_batch_size,
            timeout_s=settings.embed_timeout.total_seconds(),
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def embed(self, texts: list[str]) -> list[list[float]]:
        out: list[list[float]] = []
        for i in range(0, len(texts), self.batch_size):
            out.extend(await self._embed_batch(texts[i : i + self.batch_size]))
        return out

    async def _embed_batch(self, batch: list[str]) -> list[list[float]]:
        try:
            resp = await self._client.post(
                self.url, json={"model": self.model, "input": batch, "truncate": True}
            )
        except httpx.TimeoutException as exc:
            raise NotesAIError(ErrorCode.TIMEOUT, f"embedding timed out: {exc}") from exc
        except httpx.HTTPError as exc:
            raise NotesAIError(ErrorCode.UPSTREAM_UNAVAILABLE, f"embedder: {exc}") from exc
        if resp.status_code >= 500 or resp.status_code == 404:
            # 404 = model not pulled; retryable once someone pulls it.
            raise NotesAIError(
                ErrorCode.UPSTREAM_UNAVAILABLE,
                f"embedder HTTP {resp.status_code}: {resp.text[:200]}",
            )
        if resp.status_code >= 400:
            raise NotesAIError(
                ErrorCode.INVALID_ARGS, f"embedder HTTP {resp.status_code}: {resp.text[:200]}"
            )
        vectors = resp.json().get("embeddings") or []
        if len(vectors) != len(batch) or any(len(v) != self.dim for v in vectors):
            raise NotesAIError(
                ErrorCode.UPSTREAM_UNAVAILABLE,
                f"embedder returned {len(vectors)} vectors for {len(batch)} inputs "
                f"(expected dim {self.dim})",
                retryable=False,
            )
        return vectors


class QueryEmbeddingCache:
    """LRU of query embeddings keyed by (model, normalized query), §5.1."""

    def __init__(self, embedder: Embedder, maxsize: int = 256):
        self.embedder = embedder
        self.maxsize = maxsize
        self._cache: OrderedDict[tuple[str, str], list[float]] = OrderedDict()

    async def embed_query(self, query: str) -> list[float]:
        key = (self.embedder.model, " ".join(query.lower().split()))
        if key in self._cache:
            self._cache.move_to_end(key)
            return self._cache[key]
        [vector] = await self.embedder.embed([query])
        self._cache[key] = vector
        if len(self._cache) > self.maxsize:
            self._cache.popitem(last=False)
        return vector
