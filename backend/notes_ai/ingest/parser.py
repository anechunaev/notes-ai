"""Markdown parsing (§2.4): title, frontmatter, tags, links, headings and block line ranges.

Line numbers here are 0-based, half-open `[start, end)` like markdown-it's `token.map`; the
chunker converts them to the 1-based inclusive ranges stored in `chunks`.
"""

import posixpath
import re
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, Literal
from urllib.parse import unquote

import yaml
from markdown_it import MarkdownIt
from markdown_it.token import Token
from mdit_py_plugins.front_matter import front_matter_plugin

from notes_ai.obs.logging import get_logger

log = get_logger(__name__)

BlockKind = Literal["paragraph", "list_item", "fence", "table", "blockquote", "html", "hr", "other"]
# Blocks that are never split, even when larger than the chunk budget.
ATOMIC_KINDS = frozenset({"fence", "table", "html"})

_WIKILINK_RE = re.compile(r"(?<!!)\[\[([^\[\]|#\n]*)(#[^\[\]|\n]*)?(\|[^\[\]\n]*)?\]\]")
_MDLINK_RE = re.compile(r"(?<!!)\[[^\]\n]*\]\(<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\)")
# `#tag` preceded by start or whitespace; must contain a non-digit (so `#1` is not a tag).
_TAG_RE = re.compile(r"(?:(?<=\s)|^)#([\w][\w/-]*)", re.UNICODE)
_INLINE_CODE_RE = re.compile(r"`+[^`\n]*`+")
_NEWLINE_RE = re.compile(r"\r\n|\r|\n")


@dataclass(frozen=True)
class Heading:
    level: int
    text: str
    line: int  # 0-based line of the heading


@dataclass(frozen=True)
class Block:
    kind: BlockKind
    start: int  # 0-based, inclusive
    end: int  # 0-based, exclusive; trailing blank lines trimmed


@dataclass(frozen=True)
class Link:
    dst_path: str
    kind: Literal["wiki", "md"]
    line: int  # 1-based, as stored in note_links


@dataclass
class ParsedNote:
    title: str
    frontmatter: dict[str, Any]
    tags: list[str]
    links: list[Link]
    headings: list[Heading]
    blocks: list[Block]
    lines: list[str] = field(repr=False)
    body_start: int = 0  # first line after the frontmatter


@lru_cache(maxsize=1)
def _md() -> MarkdownIt:
    return MarkdownIt("commonmark").use(front_matter_plugin).enable("table")


def _kind(tok: Token) -> BlockKind:
    match tok.type:
        case "paragraph_open":
            return "paragraph"
        case "fence" | "code_block":
            return "fence"
        case "table_open":
            return "table"
        case "blockquote_open":
            return "blockquote"
        case "html_block":
            return "html"
        case "hr":
            return "hr"
        case _:
            return "other"


def _trim(lines: list[str], start: int, end: int) -> int:
    while end > start + 1 and not lines[end - 1].strip():
        end -= 1
    return end


def _parse_frontmatter(raw: str, path: str) -> dict[str, Any]:
    try:
        data = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        log.warning("ingest.frontmatter_invalid", path=path, error=str(exc)[:200])
        return {}
    if not isinstance(data, dict):
        return {}
    # Keep it JSON-serializable for the jsonb column (dates, sets, ...).
    return {str(k): _jsonable(v) for k, v in data.items()}


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, list | tuple | set):
        return [_jsonable(v) for v in value]
    if value is None or isinstance(value, bool | int | float | str):
        return value
    return str(value)


def _frontmatter_tags(fm: dict[str, Any]) -> list[str]:
    raw = fm.get("tags", fm.get("tag"))
    if isinstance(raw, str):
        raw = re.split(r"[,\s]+", raw)
    if not isinstance(raw, list):
        return []
    return [str(t).lstrip("#") for t in raw if str(t).strip().lstrip("#")]


def _resolve_md_link(src_path: str, target: str) -> str | None:
    if re.match(r"^[a-z][a-z0-9+.-]*:", target, re.I) or target.startswith("#"):
        return None  # URL or same-note anchor
    target = unquote(target.split("#", 1)[0])
    if not target.lower().endswith(".md"):
        return None
    joined = posixpath.normpath(posixpath.join(posixpath.dirname(src_path), target))
    return None if joined.startswith("..") else joined.lstrip("/")


def parse(path: str, text: str) -> ParsedNote:
    # Same line splitting as markdown-it, so token maps index into `lines`.
    lines = _NEWLINE_RE.split(text)
    tokens = _md().parse(text)
    frontmatter: dict[str, Any] = {}
    body_start = 0
    headings: list[Heading] = []
    blocks: list[Block] = []
    code_lines: set[int] = set()

    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok.type == "front_matter" and tok.map:
            frontmatter = _parse_frontmatter(tok.content, path)
            body_start = tok.map[1]
        elif tok.type == "heading_open" and tok.map and tok.level == 0:
            inline = tokens[i + 1]
            headings.append(Heading(int(tok.tag[1]), inline.content.strip(), tok.map[0]))
        elif tok.level == 0 and tok.nesting >= 0 and tok.map and tok.type != "front_matter":
            if tok.type in ("bullet_list_open", "ordered_list_open"):
                blocks.extend(_list_items(tokens, i, lines))
            else:
                start, end = tok.map
                blocks.append(Block(_kind(tok), start, _trim(lines, start, end)))
                if tok.type in ("fence", "code_block"):
                    code_lines.update(range(start, end))
        if tok.type in ("fence", "code_block") and tok.map:
            code_lines.update(range(*tok.map))
        i += 1

    title = _title(path, frontmatter, headings)
    tags = _frontmatter_tags(frontmatter)
    links: list[Link] = []
    for n, line in enumerate(lines):
        if n < body_start or n in code_lines:
            continue
        scrubbed = _INLINE_CODE_RE.sub("", line)
        # Heading markers (`## x`) never match: `#` must be followed by a word character.
        tags.extend(m.group(1) for m in _TAG_RE.finditer(scrubbed) if not m.group(1).isdigit())
        for m in _WIKILINK_RE.finditer(scrubbed):
            target = m.group(1).strip()
            if target:
                links.append(Link(target, "wiki", n + 1))
        for m in _MDLINK_RE.finditer(scrubbed):
            if dst := _resolve_md_link(path, m.group(1)):
                links.append(Link(dst, "md", n + 1))

    seen: dict[str, None] = {}
    for t in tags:
        seen.setdefault(t.strip().lower().rstrip("/"), None)
    return ParsedNote(
        title=title,
        frontmatter=frontmatter,
        tags=[t for t in seen if t],
        links=links,
        headings=headings,
        blocks=blocks,
        lines=lines,
        body_start=body_start,
    )


def _list_items(tokens: list[Token], i: int, lines: list[str]) -> list[Block]:
    """Top-level items of the list opened at `tokens[i]`, each a block (nested lists included)."""
    items: list[Block] = []
    depth = 0
    for tok in tokens[i:]:
        depth += tok.nesting
        if tok.type == "list_item_open" and tok.level == 1 and tok.map:
            start, end = tok.map
            items.append(Block("list_item", start, _trim(lines, start, end)))
        if depth == 0:
            break
    return items


def _title(path: str, fm: dict[str, Any], headings: list[Heading]) -> str:
    if isinstance(fm.get("title"), str) and fm["title"].strip():
        return fm["title"].strip()
    for h in headings:
        if h.level == 1 and h.text:
            return h.text
    return posixpath.splitext(posixpath.basename(path))[0]
