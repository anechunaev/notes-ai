"""Path guard (§2.6): every vault path from a client, the LLM or the filesystem passes through here.

Order: normalize → reject absolute paths, `..`, NUL and control characters → extension must be
`.md` → reject ignored dirs, hidden segments and excluded globs → client scope → `realpath` must
stay inside the vault root (rejects symlinks that resolve outside).
"""

import os
import unicodedata
from pathlib import Path, PurePosixPath

from notes_ai.core.errors import ErrorCode, NotesAIError
from notes_ai.policy.scope import Scope, matches_any

IGNORED_DIRS = frozenset({".obsidian", ".git", ".trash", ".notes-ai"})


def _reject(message: str, code: ErrorCode = ErrorCode.INVALID_ARGS) -> NotesAIError:
    return NotesAIError(code, message)


def normalize(rel_path: str) -> str:
    """Return the canonical vault-relative POSIX path, or raise `invalid_args`."""
    if not isinstance(rel_path, str) or not rel_path.strip():
        raise _reject("path is empty")
    if any(unicodedata.category(ch) == "Cc" for ch in rel_path):
        raise _reject("path contains NUL or control characters")
    rel_path = unicodedata.normalize("NFC", rel_path.replace("\\", "/"))
    if rel_path.startswith("/") or PurePosixPath(rel_path).is_absolute() or rel_path[1:3] == ":/":
        raise _reject("path must be relative to the vault")
    parts = [p for p in rel_path.split("/") if p not in ("", ".")]
    if not parts:
        raise _reject("path is empty")
    if ".." in parts:
        raise _reject("path must not contain '..'")
    return "/".join(parts)


def folder_of(rel: str) -> str:
    """A note's group: its immediate parent folder, `""` at the vault root (§2.4)."""
    return rel.rpartition("/")[0]


def ignored_reason(rel: str, exclude_globs: list[str]) -> str | None:
    """Why a normalized path is never indexed or touched, or None if it is eligible."""
    parts = rel.split("/")
    if any(p in IGNORED_DIRS for p in parts[:-1]):
        return "ignored directory"
    if any(p.startswith(".") for p in parts):
        return "hidden path"
    if not parts[-1].lower().endswith(".md"):
        return "not a Markdown file"
    if exclude_globs and matches_any(rel, exclude_globs):
        return "excluded by exclude_globs"
    return None


def is_indexable(rel: str, exclude_globs: list[str]) -> bool:
    return ignored_reason(rel, exclude_globs) is None


def resolve(
    root: Path, rel_path: str, exclude_globs: list[str], scope: Scope | None = None
) -> tuple[str, Path]:
    """Validate `rel_path` and return `(normalized_rel, absolute_path)`.

    The target need not exist (creates go through here too); its parent chain is resolved.
    """
    rel = normalize(rel_path)
    if reason := ignored_reason(rel, exclude_globs):
        raise _reject(f"{rel}: {reason}", ErrorCode.FORBIDDEN)
    if scope is not None and not scope.allows(rel):
        raise _reject(f"{rel}: outside the client's scope", ErrorCode.FORBIDDEN)
    root_real = Path(os.path.realpath(root))
    target = Path(os.path.realpath(root_real / rel))
    if not target.is_relative_to(root_real):
        raise _reject(f"{rel}: resolves outside the vault", ErrorCode.FORBIDDEN)
    # A symlink inside the vault that points elsewhere inside the vault is fine, but the real
    # target must itself be an eligible path (e.g. not a link into `.obsidian/` or `Private/`).
    real_rel = target.relative_to(root_real).as_posix()
    if real_rel != rel:
        if reason := ignored_reason(real_rel, exclude_globs):
            raise _reject(f"{rel}: symlink target {reason}", ErrorCode.FORBIDDEN)
        if scope is not None and not scope.allows(real_rel):
            raise _reject(f"{rel}: symlink target outside scope", ErrorCode.FORBIDDEN)
    return rel, root_real / rel
