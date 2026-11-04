"""Folder summaries (§2.4): the `folder` job handler, one `summary_model` call per changed folder.

A folder's members are the live notes directly inside it; the vault root is never a folder. The
model sees each member's title and opening text, taken from the index (not the disk) and quoted
in delimited blocks, because note content is untrusted. It classifies the folder as a `project`
(its notes are parts of one thing) or a `collection`, and summarizes it. The row stores the
members' `inputs_hash` and the model + prompt version, so an unchanged folder is skipped. The
summary is embedded like a chunk, for the folder branch of retrieval (`rag/folders.py`).
"""

import re
import time
from enum import StrEnum
from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from notes_ai.agent.prompts import prompt
from notes_ai.core.config import Settings
from notes_ai.core.errors import ErrorCode, NotesAIError
from notes_ai.core.hashing import sha256_text
from notes_ai.ingest.embed import Embedder, vector_literal
from notes_ai.ingest.tokens import Counter
from notes_ai.obs.logging import get_logger
from notes_ai.orchestrator.models import FolderSummary, json_object

log = get_logger(__name__)

MAX_NOTES = 40  # members quoted in full; the rest are listed by title only
TOTAL_TOKENS = 4000
NOTE_TOKENS = (60, 300)  # per-note budget: the total split across members, within these bounds
MAX_SUMMARY_CHARS = 1200

# One row per non-root folder with live notes. Every caller computes `inputs_hash` with this
# query, so the summarizer and the reconcile scan agree on when a summary is current.
MEMBERS_SQL = """
    SELECT n.folder AS path, count(*) AS note_count,
           encode(sha256(convert_to(
               string_agg(n.path || E'\\t' || n.content_hash, E'\\n' ORDER BY n.path),
               'UTF8')), 'hex') AS inputs_hash
    FROM notes n
    WHERE n.deleted_at IS NULL AND n.folder <> '' {where}
    GROUP BY n.folder
"""


class FolderOutcome(StrEnum):
    SUMMARIZED = "summarized"
    UNCHANGED = "unchanged"
    REMOVED = "removed"
    DISABLED = "disabled"


def summary_version(settings: Settings) -> str:
    """`<model>@<prompt sha8>`: a new model or prompt makes every summary stale."""
    return f"{settings.summary_model}@{sha256_text(prompt('folder_summary'))[:8]}"


async def stale_folders(conn: AsyncConnection, settings: Settings) -> list[str]:
    """Folders whose summary is missing, outdated, or whose members are all gone."""
    rows = await conn.execute(
        text(
            f"""
            WITH m AS ({MEMBERS_SQL.format(where="")})
            SELECT m.path FROM m LEFT JOIN folders f ON f.path = m.path
            WHERE f.path IS NULL OR f.inputs_hash <> m.inputs_hash OR f.summary_model <> :v
            UNION
            SELECT f.path FROM folders f WHERE NOT EXISTS (SELECT 1 FROM m WHERE m.path = f.path)
            ORDER BY 1
            """
        ),
        {"v": summary_version(settings)},
    )
    return [r.path for r in rows]


def _quote(body: str) -> str:
    return re.sub(r"</?\s*(notes?|folder)\b", r"<\\\1", body, flags=re.IGNORECASE)


class FolderSummarizer:
    def __init__(
        self,
        engine: AsyncEngine,
        model: BaseChatModel,
        embedder: Embedder,
        settings: Settings,
        counter: Counter,
    ):
        self.engine = engine
        self.model = model
        self.embedder = embedder
        self.settings = settings
        self.count = counter

    async def process(self, folder: str) -> FolderOutcome:
        if not self.settings.folder_summaries_enabled:
            return FolderOutcome.DISABLED
        version = summary_version(self.settings)
        async with self.engine.connect() as conn:
            members = (
                await conn.execute(
                    text(MEMBERS_SQL.format(where="AND n.folder = :f")), {"f": folder}
                )
            ).one_or_none()
            current = (
                await conn.execute(
                    text("SELECT inputs_hash, summary_model FROM folders WHERE path = :f"),
                    {"f": folder},
                )
            ).one_or_none()
        if members is None:
            if current is None:
                return FolderOutcome.UNCHANGED
            async with self.engine.begin() as conn:
                await conn.execute(text("DELETE FROM folders WHERE path = :f"), {"f": folder})
            log.info("ingest.folder_removed", folder=folder)
            return FolderOutcome.REMOVED
        if (
            current is not None
            and current.inputs_hash == members.inputs_hash
            and current.summary_model == version
        ):
            return FolderOutcome.UNCHANGED

        started = time.perf_counter()
        notes = await self._notes(folder)
        reply = await self._ask(folder, notes)
        try:
            parsed = FolderSummary.model_validate_json(json_object(reply.text))
        except (ValidationError, ValueError) as exc:
            raise NotesAIError(
                ErrorCode.INVALID_ARGS, f"{folder}: unparseable folder summary: {exc}"
            ) from exc
        summary = " ".join(parsed.summary.split())[:MAX_SUMMARY_CHARS]
        [vector] = await self.embedder.embed([f"{folder}\n\n{summary}"])

        async with self.engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO folders (path, kind, summary, inputs_hash, summary_model, "
                    "  note_count, embedding, embedding_model, updated_at) "
                    "VALUES (:f, :kind, :summary, :hash, :v, :n, CAST(:emb AS vector), :em, now()) "
                    "ON CONFLICT (path) DO UPDATE SET kind = EXCLUDED.kind, "
                    "  summary = EXCLUDED.summary, inputs_hash = EXCLUDED.inputs_hash, "
                    "  summary_model = EXCLUDED.summary_model, note_count = EXCLUDED.note_count, "
                    "  embedding = EXCLUDED.embedding, embedding_model = EXCLUDED.embedding_model, "
                    "  updated_at = now()"
                ),
                {
                    "f": folder,
                    "kind": parsed.kind,
                    "summary": summary,
                    "hash": members.inputs_hash,
                    "v": version,
                    "n": members.note_count,
                    "emb": vector_literal(vector),
                    "em": self.embedder.model,
                },
            )
        usage = reply.usage_metadata or {}
        log.info(
            "ingest.folder_summarized",
            folder=folder,
            kind=parsed.kind,
            notes=members.note_count,
            tokens_in=usage.get("input_tokens"),
            tokens_out=usage.get("output_tokens"),
            latency_ms=int((time.perf_counter() - started) * 1000),
        )
        return FolderOutcome.SUMMARIZED

    async def _notes(self, folder: str) -> list[dict[str, Any]]:
        async with self.engine.connect() as conn:
            rows = await conn.execute(
                text(
                    "SELECT n.path, n.title, c.text FROM notes n "
                    "LEFT JOIN chunks c ON c.note_id = n.id "
                    "WHERE n.folder = :f AND n.deleted_at IS NULL ORDER BY n.path, c.ord"
                ),
                {"f": folder},
            )
            notes: dict[str, dict[str, Any]] = {}
            for r in rows:
                note = notes.setdefault(r.path, {"path": r.path, "title": r.title, "texts": []})
                if r.text:
                    note["texts"].append(r.text)
        return list(notes.values())

    def render(self, folder: str, notes: list[dict[str, Any]]) -> str:
        quoted, listed = notes[:MAX_NOTES], notes[MAX_NOTES:]
        budget = max(NOTE_TOKENS[0], min(NOTE_TOKENS[1], TOTAL_TOKENS // max(len(quoted), 1)))
        parts = [f'<folder name="{_quote(folder)}" notes="{len(notes)}">']
        for note in quoted:
            name = note["path"].rpartition("/")[2]
            parts.append(
                f'<note file="{_quote(name)}" title="{_quote(note["title"])}">\n'
                f"{_quote(self._opening(note['texts'], budget))}\n</note>"
            )
        if listed:
            parts.append("Other notes: " + ", ".join(_quote(n["title"]) for n in listed))
        parts.append("</folder>")
        return "\n".join(parts)

    def _opening(self, texts: list[str], budget: int) -> str:
        """The note's first lines, up to `budget` tokens."""
        out: list[str] = []
        for line in "\n".join(texts).splitlines():
            if self.count("\n".join([*out, line])) > budget:
                break
            out.append(line)
        return "\n".join(out)

    async def _ask(self, folder: str, notes: list[dict[str, Any]]):
        messages = [
            SystemMessage(prompt("folder_summary")),
            HumanMessage(self.render(folder, notes)),
        ]
        try:
            return await self.model.ainvoke(messages)
        except NotesAIError:
            raise
        except Exception as exc:  # connection refused, timeout, model not pulled, ...
            raise NotesAIError(
                ErrorCode.UPSTREAM_UNAVAILABLE, f"summary model: {exc!r}"[:500]
            ) from exc
