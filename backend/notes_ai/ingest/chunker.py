"""Heading-aware chunking with line ranges (§2.4).

Every heading section is a candidate chunk. Sections over the token budget are windowed at block
boundaries (paragraphs, top-level list items, fences, tables) with ~12% overlap; small adjacent
sibling sections are merged up to the budget. Fences, tables and HTML blocks are never split.
A chunk's `text` is always an exact slice of source lines, so `line_start..line_end` can be
shown and linked verbatim.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass
from os.path import commonprefix

from notes_ai.core.hashing import sha256_text
from notes_ai.ingest.parser import ATOMIC_KINDS, ParsedNote

_LINE_END_RE = re.compile(r"\r\n|\r|\n")


@dataclass(frozen=True)
class Chunk:
    ord: int
    heading_path: list[str]
    line_start: int  # 1-based, inclusive
    line_end: int  # 1-based, inclusive
    char_start: int
    char_end: int
    text: str
    title_prefix: str
    chunk_hash: str  # sha256(text)

    @property
    def embed_text(self) -> str:
        """Contextual prefix + raw text: what gets embedded."""
        return f"{self.title_prefix}\n\n{self.text}"


@dataclass
class _Unit:
    start: int  # 0-based inclusive
    end: int  # 0-based exclusive
    tokens: int
    atomic: bool


@dataclass
class _Section:
    path: list[str]
    units: list[_Unit]

    @property
    def tokens(self) -> int:
        return sum(u.tokens for u in self.units)


def _line_offsets(text: str) -> list[int]:
    """Char offset of the start of each line in the original text (any newline style)."""
    offsets = [0]
    offsets.extend(m.end() for m in _LINE_END_RE.finditer(text))
    return offsets


def _sections(note: ParsedNote, count: Callable[[str], int]) -> list[_Section]:
    lines = note.lines

    def unit(start: int, end: int, atomic: bool = False) -> _Unit:
        return _Unit(start, end, count("\n".join(lines[start:end])), atomic)

    sections: list[_Section] = [_Section([], [])]
    stack: list[tuple[int, str]] = []
    headings = iter(note.headings)
    next_heading = next(headings, None)
    for block in note.blocks:
        while next_heading is not None and next_heading.line < block.start:
            h = next_heading
            while stack and stack[-1][0] >= h.level:
                stack.pop()
            stack.append((h.level, h.text))
            sections.append(_Section([t for _, t in stack], [unit(h.line, h.line + 1)]))
            next_heading = next(headings, None)
        sections[-1].units.append(unit(block.start, block.end, block.kind in ATOMIC_KINDS))
    for h in [next_heading, *headings]:  # trailing headings with no body
        if h is None:
            continue
        while stack and stack[-1][0] >= h.level:
            stack.pop()
        stack.append((h.level, h.text))
        sections.append(_Section([t for _, t in stack], [unit(h.line, h.line + 1)]))
    # A heading with no body of its own is carried into its first child section, so
    # "# Game ideas" travels with "## Puzzle" instead of becoming a chunk of one line.
    merged: list[_Section] = []
    for s in sections:
        if not s.units:
            continue
        prev = merged[-1] if merged else None
        if (
            prev is not None
            and prev.path
            and len(prev.units) == 1
            and s.path[: len(prev.path)] == prev.path
            and len(s.path) > len(prev.path)
        ):
            merged[-1] = _Section(s.path, prev.units + s.units)
        else:
            merged.append(s)
    return merged


def _split_unit(u: _Unit, lines: list[str], max_tokens: int, count) -> list[_Unit]:
    """Split an oversized prose block at line boundaries. Atomic blocks stay whole."""
    if u.atomic or u.tokens <= max_tokens or u.end - u.start <= 1:
        return [u]
    out: list[_Unit] = []
    start = u.start
    for i in range(u.start + 1, u.end + 1):
        piece = count("\n".join(lines[start:i]))
        if piece > max_tokens and i - 1 > start:
            out.append(_Unit(start, i - 1, count("\n".join(lines[start : i - 1])), False))
            start = i - 1
    out.append(_Unit(start, u.end, count("\n".join(lines[start : u.end])), False))
    return out


def _windows(units: list[_Unit], max_tokens: int, overlap_tokens: int) -> list[list[_Unit]]:
    windows: list[list[_Unit]] = []
    current: list[_Unit] = []
    size = 0
    new_since_overlap = False
    for u in units:
        if current and size + u.tokens > max_tokens and new_since_overlap:
            windows.append(current)
            # Carry trailing units into the next window as overlap, within the overlap budget.
            carry: list[_Unit] = []
            carried = 0
            for prev in reversed(current):
                # Blocks rarely fit a 12% budget exactly; let one trailing block use up to 2x.
                budget = overlap_tokens * 2 if not carry else overlap_tokens
                if carried + prev.tokens > budget or carried + prev.tokens + u.tokens > max_tokens:
                    break
                carry.insert(0, prev)
                carried += prev.tokens
            current, size, new_since_overlap = carry, carried, False
        current.append(u)
        size += u.tokens
        new_since_overlap = True
    if current and new_since_overlap:
        windows.append(current)
    return windows


def _can_merge(group_path: list[str], path: list[str]) -> bool:
    # Siblings, or a parent followed by its child: the shared prefix covers all but the last level.
    return len(commonprefix([group_path, path])) >= len(path) - 1


def chunk_note(
    note: ParsedNote,
    text: str,
    count: Callable[[str], int],
    max_tokens: int = 400,
    overlap: float = 0.12,
    folder: str = "",
) -> list[Chunk]:
    lines = note.lines
    offsets = _line_offsets(text)
    overlap_tokens = int(max_tokens * overlap)

    groups: list[tuple[list[str], list[_Unit]]] = []  # (heading_path, units) per chunk
    pending: tuple[list[str], list[_Unit], int] | None = None  # mergeable small sections
    for section in _sections(note, count):
        if section.tokens > max_tokens:
            if pending:
                groups.append(pending[:2])
                pending = None
            units = [p for u in section.units for p in _split_unit(u, lines, max_tokens, count)]
            groups.extend((section.path, w) for w in _windows(units, max_tokens, overlap_tokens))
            continue
        if (
            pending
            and _can_merge(pending[0], section.path)
            and pending[2] + section.tokens <= max_tokens
        ):
            path = commonprefix([pending[0], section.path])
            pending = (path, pending[1] + section.units, pending[2] + section.tokens)
        else:
            if pending:
                groups.append(pending[:2])
            pending = (section.path, list(section.units), section.tokens)
    if pending:
        groups.append(pending[:2])

    chunks: list[Chunk] = []
    for path, units in groups:
        start, end = units[0].start, units[-1].end
        body = "\n".join(lines[start:end])
        if not body.strip():
            continue
        # "{folder} / {title} > {heading path}", without repeating an H1 that is the title. The
        # folder names the project a note belongs to (§2.4); its slashes are spaced so the
        # tsvector parser reads words, not a file path.
        shown = path[1:] if path and path[0] == note.title else path
        prefix = " > ".join([note.title, *shown])
        if folder:
            prefix = f"{folder.replace('/', ' / ')} / {prefix}"
        chunks.append(
            Chunk(
                ord=len(chunks),
                heading_path=list(path),
                line_start=start + 1,
                line_end=end,
                char_start=offsets[start],
                char_end=offsets[end - 1] + len(lines[end - 1]),
                text=body,
                title_prefix=prefix,
                chunk_hash=sha256_text(body),
            )
        )
    return chunks
