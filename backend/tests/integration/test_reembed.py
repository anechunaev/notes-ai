"""Re-embedding (M6, §4.2): changing the embedding model (and dimension) re-embeds the index
into a shadow column while search keeps using the old model, then swaps it in."""

import hashlib
import math
import re

from sqlalchemy import text

from notes_ai.ingest import reembed
from notes_ai.ingest.service import IngestService
from notes_ai.policy.scope import Scope
from notes_ai.rag.search import Searcher
from tests.integration.conftest import word_count, write


class DimEmbedder:
    """Bag-of-words vectors of any dimension, named like a model."""

    def __init__(self, model: str, dim: int):
        self.model, self.dim = model, dim

    async def embed(self, texts: list[str]) -> list[list[float]]:
        out = []
        for t in texts:
            vec = [0.0] * self.dim
            for word in re.findall(r"\w+", t.lower()):
                h = int.from_bytes(hashlib.sha256(word.encode()).digest()[:4], "big")
                vec[h % self.dim] += 1
            vec[0] += 1e-6
            norm = math.sqrt(sum(v * v for v in vec))
            out.append([v / norm for v in vec])
        return out


def factory(e: reembed.Embedding) -> DimEmbedder:
    return DimEmbedder(e.model, e.dim)


async def scalar(engine, sql, **params):
    async with engine.connect() as conn:
        return (await conn.execute(text(sql), params)).scalar_one()


async def test_model_change_reembeds_then_swaps(engine, vault, make_settings):
    write(vault, "Projects/Game Ideas.md", "# Game Ideas\n\nA roguelike in a flooded library.\n")
    write(vault, "Lists/Shopping.md", "# Shopping\n\nmilk eggs bread\n")
    old = make_settings(embed_model="bow-a", embed_dim=1024)
    new = make_settings(embed_model="bow-b", embed_dim=512)
    try:
        await IngestService(
            old, embedder=DimEmbedder("bow-a", 1024), counter=word_count, make_embedder=factory
        ).run_once()
        async with engine.connect() as conn:
            active, pending = await reembed.read(conn)
        assert active == reembed.Embedding("bow-a", 1024) and pending is None

        # The config changes: the re-embed starts; the index (and search) stay on bow-a.
        service = IngestService(
            new, embedder=DimEmbedder("bow-b", 512), counter=word_count, make_embedder=factory
        )
        await service.start_embedding()
        async with engine.connect() as conn:
            active, pending = await reembed.read(conn)
        assert active.model == "bow-a" and pending == reembed.Embedding("bow-b", 512)
        assert service.indexer.embedder.model == "bow-a"
        queued = await scalar(
            engine,
            "SELECT count(*) FROM ingest_jobs WHERE reason = 'reembed' AND status = 'queued'",
        )
        assert queued == 2
        searcher = Searcher(
            engine, new, embedder=DimEmbedder("bow-b", 512), reranker=None, make_embedder=factory
        )
        searcher.active.ttl_s = 0
        during = await searcher.search("flooded library roguelike", Scope(("**",), ()))
        assert "embed" not in during.degraded and during.chunks
        assert during.chunks[0].path == "Projects/Game Ideas.md"

        # The worker fills the shadow column, then swaps it in.
        await service.drain()
        async with engine.connect() as conn:
            active, pending = await reembed.read(conn)
        assert active == reembed.Embedding("bow-b", 512) and pending is None
        assert service.indexer.embedder.model == "bow-b"
        dims = await scalar(engine, "SELECT DISTINCT vector_dims(embedding) FROM chunks")
        assert dims == 512
        assert await scalar(engine, "SELECT DISTINCT embedding_model FROM chunks") == "bow-b"
        hnsw = await scalar(
            engine, "SELECT count(*) FROM pg_indexes WHERE indexname = 'chunks_embedding_hnsw'"
        )
        assert hnsw == 1
        after = await searcher.search("flooded library roguelike", Scope(("**",), ()))
        assert "embed" not in after.degraded and after.chunks[0].path == "Projects/Game Ideas.md"

        # A later edit is indexed with the new model.
        write(vault, "Lists/Shopping.md", "# Shopping\n\nmilk eggs bread coffee\n")
        await service.run_once()
        assert await scalar(engine, "SELECT DISTINCT embedding_model FROM chunks") == "bow-b"
    finally:
        # Put the schema back to the test dimension for the other tests.
        async with engine.begin() as conn:
            await conn.execute(text("DELETE FROM service_state WHERE key LIKE 'index.%'"))
            await conn.execute(text("SELECT reembed_begin(1024)"))
            await conn.execute(text("SELECT reembed_swap()"))
