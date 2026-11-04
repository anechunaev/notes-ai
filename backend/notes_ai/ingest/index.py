"""Index one vault path: the `ingest_jobs` handler (§2.3 "Ingestion", §4.2).

The job only names a path; the handler looks at the disk to decide what to do:
- not indexable (excluded, hidden, symlink escape) → purge from the index;
- missing → soft delete, unless the mass-delete guard holds deletes;
- unchanged hash (and current `INDEX_VERSION`) → refresh mtime only;
- otherwise parse, chunk, embed only new chunks, and replace the note in one transaction.

Every indexed, moved or deleted note queues a `folder` job for its folder (and the folder it
left), so the folder summary follows its members after `folder_summary_debounce`.

A new path whose content hash matches a note whose file is gone (or that was deleted recently)
is a move: the note keeps its id, and unchanged chunks keep their ids and embeddings.
"""

import json
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from notes_ai.core.config import Settings
from notes_ai.core.errors import ErrorCode, NotesAIError
from notes_ai.core.ids import uuid7
from notes_ai.ingest import queue, state
from notes_ai.ingest.chunker import Chunk, chunk_note
from notes_ai.ingest.embed import Embedder, vector_literal
from notes_ai.ingest.parser import ParsedNote, parse
from notes_ai.ingest.tokens import Counter, get_counter
from notes_ai.obs.logging import get_logger
from notes_ai.vault.fs import NoteFile, VaultFS
from notes_ai.vault.guard import folder_of

log = get_logger(__name__)

# How long a soft-deleted note can still be claimed by a create with the same content (a move
# whose halves were seen far apart, e.g. across a reconcile pass).
MOVE_REVIVE_WINDOW = timedelta(minutes=10)
# Bump when chunking or the chunk prefix changes: reconcile re-indexes notes below it.
# 2: the folder joined the chunk prefix.
INDEX_VERSION = 2


class Outcome(StrEnum):
    INDEXED = "indexed"
    MOVED = "moved"
    UNCHANGED = "unchanged"
    DELETED = "deleted"
    PURGED = "purged"
    ABSENT = "absent"
    HELD = "held"


class DeletesHeld(Exception):
    """The mass-delete guard is active; the delete job waits."""


@dataclass
class _OldChunk:
    id: UUID
    chunk_hash: str
    title_prefix: str
    reusable: bool


class Indexer:
    def __init__(
        self,
        engine: AsyncEngine,
        vault: VaultFS,
        embedder: Embedder,
        settings: Settings,
        counter: Counter | None = None,
        allow_mass_delete: bool = False,
    ):
        self.engine = engine
        self.vault = vault
        self.embedder = embedder
        self.settings = settings
        self.count = counter or get_counter(settings.embed_tokenizer)
        self.allow_mass_delete = allow_mass_delete
        # `ingest --once` drops the debounce so a single pass leaves summaries current.
        self.folder_delay = settings.folder_summary_debounce

    async def process(self, rel: str) -> Outcome:
        if not self.vault.is_indexable(rel):
            return await self.purge(rel, "not indexable")
        try:
            stat = self.vault.stat(rel)
        except NotesAIError as exc:
            if exc.code == ErrorCode.FORBIDDEN:
                return await self.purge(rel, exc.message)
            raise
        if stat is None:
            return await self.delete(rel)
        try:
            file = self.vault.read(rel)
        except NotesAIError as exc:
            if exc.code == ErrorCode.NOT_FOUND:
                return await self.delete(rel)
            if exc.code == ErrorCode.TOO_LARGE:
                log.warning("ingest.too_large", path=rel, size=stat.size)
                return await self.purge(rel, "too large")
            raise
        return await self.upsert(file)

    # Upsert

    async def upsert(self, file: NoteFile) -> Outcome:
        rel = file.path
        async with self.engine.connect() as conn:
            existing = (
                await conn.execute(
                    text(
                        "SELECT id, content_hash, deleted_at, index_version "
                        "FROM notes WHERE path = :p"
                    ),
                    {"p": rel},
                )
            ).one_or_none()
        if (
            existing
            and existing.deleted_at is None
            and existing.content_hash == file.content_hash
            and existing.index_version == INDEX_VERSION
        ):
            async with self.engine.begin() as conn:
                await conn.execute(
                    text("UPDATE notes SET mtime = :m, size_bytes = :s WHERE id = :id"),
                    {"m": file.mtime, "s": file.size, "id": existing.id},
                )
            return Outcome.UNCHANGED

        parsed = parse(rel, file.text)
        chunks = chunk_note(
            parsed,
            file.text,
            self.count,
            self.settings.chunk_max_tokens,
            self.settings.chunk_overlap,
            folder_of(rel),
        )
        move_from = None if existing else await self._find_move_source(rel, file.content_hash)
        note_id: UUID = existing.id if existing else (move_from.id if move_from else uuid7())

        old = await self._old_chunks(note_id)
        reuse, to_embed = self._plan_reuse(old, chunks)
        vectors = await self.embedder.embed([chunks[i].embed_text for i in to_embed])
        new_vectors = dict(zip(to_embed, vectors, strict=True))

        async with self.engine.begin() as conn:
            await self._lock(conn, rel, *([move_from.path] if move_from else []))
            current = await self._old_chunks(note_id, conn)
            if not set(reuse.values()) <= {c.id for c in current}:
                # Chunks we planned to reuse vanished meanwhile; retry from scratch.
                raise NotesAIError(ErrorCode.CONFLICT, f"{rel}: chunks changed during indexing")
            await self._write_note(conn, note_id, file, parsed)
            await self._write_chunks(conn, note_id, chunks, reuse, new_vectors, current)
            await self._write_tags_links(conn, note_id, parsed)
            await self._resolve_links(conn, note_id, rel, move_from.path if move_from else None)
            await self._queue_folders(conn, rel, *([move_from.path] if move_from else []))
            op = "moved" if move_from else "indexed"
            await self._notify(conn, note_id, op)

        log.info(
            "ingest.indexed",
            path=rel,
            note_id=str(note_id),
            chunks=len(chunks),
            embedded=len(to_embed),
            moved_from=move_from.path if move_from else None,
        )
        return Outcome.MOVED if move_from else Outcome.INDEXED

    async def _find_move_source(self, rel: str, content_hash: str) -> Any:
        async with self.engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT id, path, deleted_at FROM notes "
                        "WHERE content_hash = :h AND path <> :p "
                        "  AND (deleted_at IS NULL OR deleted_at > now() - :win) "
                        "ORDER BY deleted_at DESC NULLS FIRST, indexed_at DESC"
                    ),
                    {"h": content_hash, "p": rel, "win": MOVE_REVIVE_WINDOW},
                )
            ).all()
        for row in rows:
            if row.deleted_at is not None:
                return row
            try:
                gone = self.vault.stat(row.path) is None
            except NotesAIError:
                gone = True
            if gone:
                return row
        return None

    async def _old_chunks(
        self, note_id: UUID, conn: AsyncConnection | None = None
    ) -> list[_OldChunk]:
        sql = text(
            "SELECT id, chunk_hash, title_prefix, "
            "  (embedding IS NOT NULL AND embedding_model = :model) AS reusable "
            "FROM chunks WHERE note_id = :id ORDER BY ord"
        )
        params = {"id": note_id, "model": self.embedder.model}
        if conn is not None:
            rows = (await conn.execute(sql, params)).all()
        else:
            async with self.engine.connect() as c:
                rows = (await c.execute(sql, params)).all()
        return [_OldChunk(r.id, r.chunk_hash, r.title_prefix, r.reusable) for r in rows]

    @staticmethod
    def _plan_reuse(old: list[_OldChunk], chunks: list[Chunk]) -> tuple[dict[int, UUID], list[int]]:
        """Map new chunk index → old chunk id when text and prefix are unchanged."""
        pool: dict[tuple[str, str], list[UUID]] = {}
        for c in old:
            if c.reusable:
                pool.setdefault((c.chunk_hash, c.title_prefix), []).append(c.id)
        reuse: dict[int, UUID] = {}
        to_embed: list[int] = []
        for i, ch in enumerate(chunks):
            ids = pool.get((ch.chunk_hash, ch.title_prefix))
            if ids:
                reuse[i] = ids.pop(0)
            else:
                to_embed.append(i)
        return reuse, to_embed

    async def _write_note(
        self, conn: AsyncConnection, note_id: UUID, file: NoteFile, parsed: ParsedNote
    ) -> None:
        await conn.execute(
            text(
                "INSERT INTO notes (id, path, title, frontmatter, content_hash, size_bytes, mtime, "
                "  indexed_at, deleted_at, index_version) "
                "VALUES (:id, :path, :title, CAST(:fm AS jsonb), :hash, :size, :mtime, "
                "  now(), NULL, :iv) "
                "ON CONFLICT (id) DO UPDATE SET path = EXCLUDED.path, title = EXCLUDED.title, "
                "  frontmatter = EXCLUDED.frontmatter, content_hash = EXCLUDED.content_hash, "
                "  size_bytes = EXCLUDED.size_bytes, mtime = EXCLUDED.mtime, indexed_at = now(), "
                "  deleted_at = NULL, index_version = EXCLUDED.index_version"
            ),
            {
                "id": note_id,
                "path": file.path,
                "title": parsed.title,
                "fm": json.dumps(parsed.frontmatter, ensure_ascii=False),
                "hash": file.content_hash,
                "size": file.size,
                "mtime": file.mtime,
                "iv": INDEX_VERSION,
            },
        )

    async def _write_chunks(
        self,
        conn: AsyncConnection,
        note_id: UUID,
        chunks: list[Chunk],
        reuse: dict[int, UUID],
        new_vectors: dict[int, list[float]],
        current: list[_OldChunk],
    ) -> None:
        keep = set(reuse.values())
        drop = [c.id for c in current if c.id not in keep]
        if drop:
            await conn.execute(text("DELETE FROM chunks WHERE id = ANY(:ids)"), {"ids": drop})
        # Park kept rows on negative ords so renumbering can't collide with UNIQUE (note_id, ord).
        await conn.execute(
            text("UPDATE chunks SET ord = -1 - ord WHERE note_id = :id"), {"id": note_id}
        )
        for i, ch in enumerate(chunks):
            params = {
                "note_id": note_id,
                "ord": ch.ord,
                "hp": ch.heading_path,
                "ls": ch.line_start,
                "le": ch.line_end,
                "cs": ch.char_start,
                "ce": ch.char_end,
                "text": ch.text,
                "prefix": ch.title_prefix,
                "hash": ch.chunk_hash,
            }
            if i in reuse:
                await conn.execute(
                    text(
                        "UPDATE chunks SET ord = :ord, heading_path = :hp, line_start = :ls, "
                        "  line_end = :le, char_start = :cs, char_end = :ce, text = :text "
                        "WHERE id = :id"
                    ),
                    {**params, "id": reuse[i]},
                )
            else:
                await conn.execute(
                    text(
                        "INSERT INTO chunks (id, note_id, ord, heading_path, line_start, line_end, "
                        "  char_start, char_end, text, title_prefix, chunk_hash, embedding, "
                        "  embedding_model) "
                        "VALUES (:id, :note_id, :ord, :hp, :ls, :le, :cs, :ce, :text, :prefix, "
                        "  :hash, CAST(:emb AS vector), :model)"
                    ),
                    {
                        **params,
                        "id": uuid7(),
                        "emb": vector_literal(new_vectors[i]),
                        "model": self.embedder.model,
                    },
                )

    async def _write_tags_links(
        self, conn: AsyncConnection, note_id: UUID, parsed: ParsedNote
    ) -> None:
        await conn.execute(text("DELETE FROM note_tags WHERE note_id = :id"), {"id": note_id})
        await conn.execute(text("DELETE FROM note_links WHERE src_note_id = :id"), {"id": note_id})
        for tag in parsed.tags:
            await conn.execute(
                text(
                    "INSERT INTO note_tags (note_id, tag) VALUES (:id, :tag) ON CONFLICT DO NOTHING"
                ),
                {"id": note_id, "tag": tag},
            )
        for link in parsed.links:
            await conn.execute(
                text(
                    "INSERT INTO note_links (src_note_id, dst_path, kind, line) "
                    "VALUES (:id, :dst, :kind, :line)"
                ),
                {"id": note_id, "dst": link.dst_path, "kind": link.kind, "line": link.line},
            )

    # Delete / purge

    async def delete(self, rel: str) -> Outcome:
        """The file is gone from disk: soft delete, unless deletes are being held."""
        if not self.allow_mass_delete:
            if not self.vault.root_ok():
                raise DeletesHeld("vault root missing or unreadable")
            async with self.engine.connect() as conn:
                held = await state.get_states(conn, state.VAULT_GUARD)
                if held:
                    raise DeletesHeld(held[state.VAULT_GUARD].get("reason", "mass-delete guard"))
                await self._rolling_guard(conn, rel)
        return await self._remove(rel)

    async def _rolling_guard(self, conn: AsyncConnection, rel: str) -> None:
        """Watcher deletes trickle in one by one; hold them once too many vanish in one window."""
        row = (
            await conn.execute(
                text(
                    "SELECT count(*) FILTER (WHERE deleted_at IS NULL) AS live, "
                    "  count(*) FILTER (WHERE deleted_at > now() - :win) AS recent "
                    "FROM notes"
                ),
                {"win": self.settings.reconcile_interval},
            )
        ).one()
        vanished = row.recent + 1
        total = row.live + row.recent
        if (
            vanished >= self.settings.mass_delete_min
            and vanished > self.settings.mass_delete_ratio * total
        ):
            reason = (
                f"{vanished} of {total} notes vanished within {self.settings.reconcile_interval}"
            )
            async with self.engine.begin() as wconn:
                await state.set_state(
                    wconn,
                    state.VAULT_GUARD,
                    {"reason": reason, "missing": vanished, "total": total},
                )
            log.warning("ingest.mass_delete_held", path=rel, reason=reason)
            raise DeletesHeld(reason)

    async def purge(self, rel: str, reason: str) -> Outcome:
        """The path is no longer indexable (excluded, hidden, too large): drop it, no guard."""
        outcome = await self._remove(rel)
        if outcome is Outcome.DELETED:
            log.info("ingest.purged", path=rel, reason=reason)
            return Outcome.PURGED
        return outcome

    async def _remove(self, rel: str) -> Outcome:
        async with self.engine.begin() as conn:
            await self._lock(conn, rel)
            row = (
                await conn.execute(
                    text("SELECT id FROM notes WHERE path = :p AND deleted_at IS NULL"), {"p": rel}
                )
            ).one_or_none()
            if row is None:
                return Outcome.ABSENT
            await conn.execute(
                text("UPDATE notes SET deleted_at = now() WHERE id = :id"), {"id": row.id}
            )
            await conn.execute(text("DELETE FROM chunks WHERE note_id = :id"), {"id": row.id})
            await conn.execute(text("DELETE FROM note_tags WHERE note_id = :id"), {"id": row.id})
            await conn.execute(
                text("DELETE FROM note_links WHERE src_note_id = :id"), {"id": row.id}
            )
            await self._resolve_links(conn, row.id, rel, None)
            await self._queue_folders(conn, rel)
            await self._notify(conn, row.id, "deleted")
        log.info("ingest.deleted", path=rel, note_id=str(row.id))
        return Outcome.DELETED

    # Shared helpers

    @staticmethod
    async def _lock(conn: AsyncConnection, *paths: str) -> None:
        """Per-path transaction lock, shared with the write tools (§2.6). Sorted: no deadlocks."""
        for p in sorted(set(paths)):
            await conn.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:p, 0))"), {"p": p}
            )

    async def _queue_folders(self, conn: AsyncConnection, *paths: str) -> None:
        """Re-summarize the folders these notes are (or were) in. The root is not a folder."""
        if not self.settings.folder_summaries_enabled:
            return
        for folder in sorted({folder_of(p) for p in paths} - {""}):
            await queue.enqueue(conn, folder, "folder", self.folder_delay)

    @staticmethod
    async def _resolve_links(
        conn: AsyncConnection, note_id: UUID, path: str, old_path: str | None
    ) -> None:
        """(Re)resolve `dst_note_id` for this note's links and for links that point at it.

        `md` links hold a vault path; wikilinks hold a name that may omit folders and `.md`,
        so they match by path suffix (shortest path wins, like Obsidian).
        """
        await conn.execute(
            text(
                """
                WITH affected AS (
                    SELECT l.id,
                           CASE WHEN lower(l.dst_path) LIKE '%.md' THEN l.dst_path
                                ELSE l.dst_path || '.md' END AS cand,
                           l.kind
                    FROM note_links l
                    WHERE l.src_note_id = :id
                       OR l.dst_note_id = :id
                       OR (l.dst_note_id IS NULL AND (
                           right(:path, length(l.dst_path)) = l.dst_path
                           OR right(:path, length(l.dst_path) + 3) = l.dst_path || '.md'))
                       OR (CAST(:old AS text) IS NOT NULL AND l.dst_path IN (
                           CAST(:old AS text), regexp_replace(CAST(:old AS text), '\\.md$', '')))
                )
                UPDATE note_links l SET dst_note_id = (
                    SELECT n.id FROM notes n
                    WHERE n.deleted_at IS NULL
                      AND (n.path = a.cand OR (
                          a.kind = 'wiki'
                          AND right(n.path, length(a.cand) + 1) = '/' || a.cand))
                    ORDER BY length(n.path), n.path LIMIT 1)
                FROM affected a WHERE l.id = a.id
                """
            ),
            {"id": note_id, "path": path, "old": old_path},
        )

    @staticmethod
    async def _notify(conn: AsyncConnection, note_id: UUID, op: str) -> None:
        # Payload carries only ids (§2.9); listeners re-read what they need.
        await conn.execute(
            text("SELECT pg_notify('note_changed', :payload)"), {"payload": f"{op}:{note_id}"}
        )
