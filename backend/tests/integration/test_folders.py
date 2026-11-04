"""Folders as projects on a real Postgres: summary jobs, index versioning, expansion and scope."""

import json

from langchain_core.messages import AIMessage
from sqlalchemy import text

from notes_ai.ingest.index import INDEX_VERSION
from notes_ai.ingest.service import IngestService
from notes_ai.policy.scope import Scope
from notes_ai.rag.search import Searcher, build_where
from tests.integration.conftest import FakeEmbedder, word_count, write


class FakeSummaryModel:
    """Answers from the folder name in the prompt, so job order doesn't matter."""

    def __init__(self) -> None:
        self.folders: list[str] = []

    async def ainvoke(self, messages):
        body = messages[-1].content
        name = body.split('name="', 1)[1].split('"', 1)[0]
        self.folders.append(name)
        if name == "Projects":
            reply = {"kind": "collection", "summary": "Unrelated projects: a home lab."}
        else:
            reply = {"kind": "project", "summary": f"{name}: a tide-pool video game."}
        return AIMessage(json.dumps(reply))


def write_vault(vault) -> None:
    write(vault, "Tide Garden/Vision.md", "# Vision\nA video game about a tide pool roguelite.\n")
    write(vault, "Tide Garden/Art Style.md", "# Art Style\nWatercolour palette seen from above.\n")
    write(vault, "Tide Garden/Combat Loop.md", "# Combat Loop\nWaves push creatures inland.\n")
    write(vault, "Projects/Home Lab.md", "# Home Lab\nA NAS and a mini PC rack.\n")
    write(vault, "Projects/Racing.md", "# Racing\nA video game about racing snails.\n")
    write(vault, "Inbox.md", "# Inbox\nBuy milk.\n")


def service(settings, model=None) -> IngestService:
    return IngestService(
        settings,
        embedder=FakeEmbedder(),
        counter=word_count,
        summary_model=model or FakeSummaryModel(),
    )


async def folder_rows(engine) -> dict[str, dict]:
    async with engine.connect() as conn:
        rows = await conn.execute(text("SELECT path, kind, summary, note_count FROM folders"))
        return {r.path: dict(r._mapping) for r in rows}


async def test_summaries_follow_their_members(engine, vault, make_settings):
    write_vault(vault)
    settings = make_settings(folder_summaries_enabled=True, chunk_max_tokens=400)
    model = FakeSummaryModel()
    await service(settings, model).run_once()

    rows = await folder_rows(engine)
    assert set(rows) == {"Tide Garden", "Projects"}  # the root is not a folder
    assert rows["Tide Garden"]["kind"] == "project" and rows["Tide Garden"]["note_count"] == 3
    assert rows["Projects"]["kind"] == "collection"
    assert sorted(model.folders) == ["Projects", "Tide Garden"]

    # Unchanged members: no model call.
    model.folders.clear()
    await service(settings, model).run_once()
    assert model.folders == []

    # A move re-summarizes both folders; emptying a folder removes its summary.
    (vault / "Projects/Racing.md").rename(vault / "Tide Garden/Racing.md")
    await service(settings, model).run_once()
    assert sorted(model.folders) == ["Projects", "Tide Garden"]
    assert (await folder_rows(engine))["Tide Garden"]["note_count"] == 4
    (vault / "Projects/Home Lab.md").unlink()
    await service(settings, model).run_once()
    assert set(await folder_rows(engine)) == {"Tide Garden"}


async def test_old_index_version_is_rechunked_with_the_folder_prefix(engine, vault, make_settings):
    write_vault(vault)
    settings = make_settings(chunk_max_tokens=400)
    await service(settings).run_once()
    async with engine.begin() as conn:
        await conn.execute(text("UPDATE notes SET index_version = 1"))
        await conn.execute(text("UPDATE chunks SET title_prefix = 'old'"))
    await service(settings).run_once()
    async with engine.connect() as conn:
        rows = (
            await conn.execute(
                text(
                    "SELECT n.path, n.index_version, c.title_prefix "
                    "FROM chunks c JOIN notes n ON n.id = c.note_id"
                )
            )
        ).all()
    prefixes = {r.path: r.title_prefix for r in rows}
    assert {r.index_version for r in rows} == {INDEX_VERSION}
    assert prefixes["Tide Garden/Art Style.md"] == "Tide Garden / Art Style"
    assert prefixes["Inbox.md"] == "Inbox"


async def indexed(vault, make_settings, **overrides):
    write_vault(vault)
    settings = make_settings(folder_summaries_enabled=True, chunk_max_tokens=400, **overrides)
    await service(settings).run_once()
    return settings


async def test_project_folders_pull_in_their_siblings(engine, vault, make_settings):
    settings = await indexed(vault, make_settings)
    searcher = Searcher(engine, settings, embedder=FakeEmbedder(), reranker=None)
    result = await searcher.search("video game", Scope.owner(), k=2)

    via = {c.path: c.via for c in result.chunks}
    assert via["Tide Garden/Vision.md"] == "search"
    # Siblings that never say "video game" come along with their project...
    assert via["Tide Garden/Art Style.md"] == "folder"
    assert via["Tide Garden/Combat Loop.md"] == "folder"
    # ...but a collection folder is not expanded.
    assert "Projects/Home Lab.md" not in via
    folders = {f.path: f for f in result.folders}
    assert folders["Tide Garden"].kind == "project"
    assert [m["title"] for m in folders["Tide Garden"].members] == [
        "Art Style",
        "Combat Loop",
        "Vision",
    ]
    assert len({c.chunk_id for c in result.chunks}) == len(result.chunks)

    off = settings.model_copy(update={"folder_expand_enabled": False})
    plain = await Searcher(engine, off, embedder=FakeEmbedder(), reranker=None).search(
        "video game", Scope.owner(), k=2
    )
    assert all(c.via == "search" for c in plain.chunks) and plain.folders == []


async def test_expansion_respects_the_evidence_cap(engine, vault, make_settings):
    settings = await indexed(vault, make_settings, evidence_max=3)
    result = await Searcher(engine, settings, embedder=FakeEmbedder(), reranker=None).search(
        "video game", Scope.owner(), k=2
    )
    assert len(result.chunks) == 3


async def test_scope_hides_denied_siblings_and_the_folder_summary(engine, vault, make_settings):
    settings = await indexed(vault, make_settings)
    searcher = Searcher(engine, settings, embedder=FakeEmbedder(), reranker=None)
    scope = Scope(("**",), ("Tide Garden/Combat Loop.md",))
    result = await searcher.search("video game tide pool", scope, k=4)

    assert "Tide Garden/Combat Loop.md" not in {c.path for c in result.chunks}
    assert "Tide Garden/Art Style.md" in {c.path for c in result.chunks}
    [tide] = [f for f in result.folders if f.path == "Tide Garden"]
    # The summary was generated from the denied note too, so this client never sees it.
    assert tide.summary is None and tide.kind is None
    assert "Combat Loop" not in [m["title"] for m in tide.members]
    # Folder hits are withheld the same way: a match on the summary alone doesn't count.
    hits = await searcher.folders.hits("tide", None, *_where(scope))
    assert hits == []
    assert await searcher.folders.hits("tide", None, *_where(Scope.owner())) == ["Tide Garden"]


def _where(scope: Scope):
    return build_where(scope, None)
