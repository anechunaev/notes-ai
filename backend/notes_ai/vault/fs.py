"""VaultFS: the only way the app touches vault files.

Writes are atomic (temp file in `.notes-ai/tmp/` on the same filesystem → fsync → `os.replace`)
and never clobber: create and move link the new name into place, which fails if it exists.
Deletes move the file into `.notes-ai/trash/<timestamp>/<path>`. Locking, snapshots and audit are
the caller's job (`tools/write.py`); this layer only guarantees no partial or lost file.
"""

import os
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from notes_ai.core.errors import ErrorCode, NotesAIError
from notes_ai.core.hashing import sha256_bytes
from notes_ai.policy.scope import Scope
from notes_ai.vault import guard


@dataclass(frozen=True)
class FileStat:
    path: str
    size: int
    mtime: datetime


@dataclass(frozen=True)
class NoteFile:
    path: str
    data: bytes
    content_hash: str
    size: int
    mtime: datetime

    @property
    def text(self) -> str:
        # Notes are UTF-8; undecodable bytes are replaced rather than failing the whole note.
        return self.data.decode("utf-8", errors="replace").removeprefix("﻿")


def _mtime(st: os.stat_result) -> datetime:
    # Exact to the microsecond (Postgres precision), so reconcile can compare mtimes for equality.
    ns = st.st_mtime_ns
    return datetime.fromtimestamp(ns // 1_000_000_000, UTC).replace(
        microsecond=(ns // 1000) % 1_000_000
    )


APP_DIR = ".notes-ai"
TRASH_DIR = f"{APP_DIR}/trash"
TMP_DIR = f"{APP_DIR}/tmp"


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class VaultFS:
    def __init__(self, root: Path, exclude_globs: list[str], max_note_bytes: int = 1_000_000):
        self.root = Path(root)
        self.exclude_globs = list(exclude_globs)
        self.max_note_bytes = max_note_bytes

    def resolve(self, rel_path: str, scope: Scope | None = None) -> tuple[str, Path]:
        return guard.resolve(self.root, rel_path, self.exclude_globs, scope)

    def is_indexable(self, rel: str) -> bool:
        return guard.is_indexable(rel, self.exclude_globs)

    def root_ok(self) -> bool:
        """The vault is mounted and readable. Never purge the index when this is False."""
        try:
            return self.root.is_dir() and os.access(self.root, os.R_OK | os.X_OK)
        except OSError:
            return False

    def stat(self, rel_path: str, scope: Scope | None = None) -> FileStat | None:
        rel, abs_path = self.resolve(rel_path, scope)
        try:
            st = abs_path.stat()
        except FileNotFoundError:
            return None
        if not abs_path.is_file():
            return None
        return FileStat(rel, st.st_size, _mtime(st))

    def read(self, rel_path: str, scope: Scope | None = None) -> NoteFile:
        rel, abs_path = self.resolve(rel_path, scope)
        try:
            with open(abs_path, "rb") as fh:
                st = os.fstat(fh.fileno())
                if st.st_size > self.max_note_bytes:
                    raise NotesAIError(
                        ErrorCode.TOO_LARGE, f"{rel}: {st.st_size} bytes exceeds the note limit"
                    )
                data = fh.read()
        except (FileNotFoundError, IsADirectoryError, NotADirectoryError) as exc:
            raise NotesAIError(ErrorCode.NOT_FOUND, f"{rel}: not found") from exc
        return NoteFile(rel, data, sha256_bytes(data), len(data), _mtime(st))

    def walk(self) -> Iterator[FileStat]:
        """Every indexable note. Ignored and hidden directories are pruned without descending."""
        root = Path(os.path.realpath(self.root))
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            dirnames[:] = sorted(
                d for d in dirnames if d not in guard.IGNORED_DIRS and not d.startswith(".")
            )
            base = Path(dirpath).relative_to(root).as_posix()
            for name in sorted(filenames):
                rel = name if base == "." else f"{base}/{name}"
                if not self.is_indexable(rel):
                    continue
                try:
                    stat = self.stat(rel)
                except NotesAIError:
                    continue  # e.g. a symlink that escapes the vault
                if stat is not None:
                    yield stat

    # -- writes ---------------------------------------------------------------------------

    def _real_root(self) -> Path:
        return Path(os.path.realpath(self.root))

    def _tmp_file(self, data: bytes, mode: int | None = None) -> Path:
        tmp_dir = self._real_root() / TMP_DIR
        tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp = tmp_dir / f"{uuid.uuid4()}.tmp"
        with open(tmp, "xb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if mode is not None:
            os.chmod(tmp, mode)
        return tmp

    def _check_size(self, rel: str, data: bytes) -> None:
        if len(data) > self.max_note_bytes:
            raise NotesAIError(ErrorCode.TOO_LARGE, f"{rel}: content exceeds the note size limit")

    def _link_new(self, src: Path, rel: str, abs_path: Path) -> None:
        """Give `src` the name `abs_path`, failing with `exists` instead of overwriting."""
        abs_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.link(src, abs_path)
        except FileExistsError as exc:
            raise NotesAIError(ErrorCode.EXISTS, f"{rel}: a note already exists here") from exc
        _fsync_dir(abs_path.parent)

    def write(self, rel_path: str, data: bytes, scope: Scope | None = None) -> NoteFile:
        """Replace an existing note's bytes atomically, keeping its file mode."""
        rel, abs_path = self.resolve(rel_path, scope)
        self._check_size(rel, data)
        try:
            mode = abs_path.stat().st_mode & 0o7777
        except FileNotFoundError as exc:
            raise NotesAIError(ErrorCode.NOT_FOUND, f"{rel}: not found") from exc
        tmp = self._tmp_file(data, mode)
        try:
            os.replace(tmp, abs_path)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        _fsync_dir(abs_path.parent)
        return self.read(rel)

    def create(self, rel_path: str, data: bytes, scope: Scope | None = None) -> NoteFile:
        """Create a new note (and its folders). Fails with `exists` if the path is taken."""
        rel, abs_path = self.resolve(rel_path, scope)
        self._check_size(rel, data)
        tmp = self._tmp_file(data)
        try:
            self._link_new(tmp, rel, abs_path)
        finally:
            tmp.unlink(missing_ok=True)
        return self.read(rel)

    def move(self, rel_path: str, new_rel_path: str, scope: Scope | None = None) -> str:
        """Rename a note without overwriting the target. Returns the new normalized path."""
        rel, abs_path = self.resolve(rel_path, scope)
        new_rel, new_abs = self.resolve(new_rel_path, scope)
        if not abs_path.is_file():
            raise NotesAIError(ErrorCode.NOT_FOUND, f"{rel}: not found")
        self._link_new(abs_path, new_rel, new_abs)
        abs_path.unlink()
        _fsync_dir(abs_path.parent)
        return new_rel

    def trash(self, rel_path: str, scope: Scope | None = None, now: datetime | None = None) -> str:
        """Move a note to `.notes-ai/trash/<timestamp>/<path>`. Returns the trash path."""
        rel, abs_path = self.resolve(rel_path, scope)
        if not abs_path.is_file():
            raise NotesAIError(ErrorCode.NOT_FOUND, f"{rel}: not found")
        stamp = (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%S%fZ")
        trash_rel = f"{TRASH_DIR}/{stamp}/{rel}"
        target = self._real_root() / trash_rel
        target.parent.mkdir(parents=True, exist_ok=True)
        os.link(abs_path, target)  # a fresh timestamp dir: never exists
        abs_path.unlink()
        _fsync_dir(abs_path.parent)
        _fsync_dir(target.parent)
        return trash_rel

    def read_trash(self, trash_rel: str) -> bytes:
        return self._trash_path(trash_rel).read_bytes()

    def restore(self, trash_rel: str, rel_path: str, scope: Scope | None = None) -> str:
        """Move a trashed note back. If `rel_path` is taken, `<name> (restored).md` is used
        (then `(restored 2)`, ...). Returns the path it was restored to."""
        src = self._trash_path(trash_rel)
        if not src.is_file():
            raise NotesAIError(ErrorCode.NOT_FOUND, f"{trash_rel}: no longer in the trash")
        rel = guard.normalize(rel_path)
        stem = rel.removesuffix(".md")
        for n in range(1, 100):
            candidate = (
                rel
                if n == 1
                else (f"{stem} (restored).md" if n == 2 else f"{stem} (restored {n - 1}).md")
            )
            cand_rel, cand_abs = self.resolve(candidate, scope)
            try:
                self._link_new(src, cand_rel, cand_abs)
            except NotesAIError as exc:
                if exc.code == ErrorCode.EXISTS:
                    continue
                raise
            src.unlink()
            return cand_rel
        raise NotesAIError(ErrorCode.EXISTS, f"{rel}: no free name to restore to")

    def purge_trash(self, trash_rel: str) -> bool:
        """Retention (§2.6): permanently remove a trashed file after `trash_ttl`, and its
        timestamp directory once empty. Only paths inside `.notes-ai/trash/` are accepted: this
        is never a way to unlink a note. Returns False if the file was already gone."""
        path = self._trash_path(trash_rel)
        try:
            path.unlink()
        except FileNotFoundError:
            return False
        trash_root = self._real_root() / TRASH_DIR
        parent = path.parent
        while parent != trash_root and parent.is_relative_to(trash_root):
            try:
                parent.rmdir()
            except OSError:  # not empty
                break
            parent = parent.parent
        return True

    def _trash_path(self, trash_rel: str) -> Path:
        rel = guard.normalize(trash_rel)
        if not rel.startswith(f"{TRASH_DIR}/"):
            raise NotesAIError(ErrorCode.INVALID_ARGS, f"{rel}: not a trash path")
        root = self._real_root()
        path = Path(os.path.realpath(root / rel))
        if not path.is_relative_to(root / TRASH_DIR):
            raise NotesAIError(ErrorCode.FORBIDDEN, f"{rel}: resolves outside the trash")
        return path
