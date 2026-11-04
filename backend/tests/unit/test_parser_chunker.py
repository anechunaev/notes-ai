from notes_ai.ingest.chunker import chunk_note
from notes_ai.ingest.parser import parse


def words(text: str) -> int:
    return len(text.split())


def check_ranges(text: str, chunks) -> None:
    """Every chunk is an exact slice of source lines and of source characters."""
    lines = text.replace("\r\n", "\n").split("\n")
    for ch in chunks:
        assert ch.text == "\n".join(lines[ch.line_start - 1 : ch.line_end])
        assert text[ch.char_start : ch.char_end].replace("\r\n", "\n") == ch.text


def test_title_precedence():
    assert parse("a/b.md", "---\ntitle: FM\n---\n# H1\n").title == "FM"
    assert parse("a/b.md", "intro\n\n## H2\n# H1\n").title == "H1"
    assert parse("a/My Note.md", "no headings\n").title == "My Note"


def test_tags_links_and_frontmatter():
    note = parse(
        "Projects/x.md",
        "---\ntags: Games, ideas\ndate: 2024-01-02\n---\n"
        "# Plan #Urgent\n\nSee [[Other|alias]], [[Folder/Deep#Heading]] and [doc](../Docs/a.md).\n"
        "Not a link: [site](https://example.com) or ![img](pic.md). Issue #12. `#code`\n\n"
        "```\n#nottag [[notlink]]\n```\n",
    )
    assert note.frontmatter == {"tags": "Games, ideas", "date": "2024-01-02"}
    assert note.tags == ["games", "ideas", "urgent"]
    assert [(lk.dst_path, lk.kind, lk.line) for lk in note.links] == [
        ("Other", "wiki", 7),
        ("Folder/Deep", "wiki", 7),
        ("Docs/a.md", "md", 7),
    ]


def test_invalid_frontmatter_is_ignored():
    note = parse("a.md", "---\ntitle: [unclosed\n---\n# Real\n")
    assert note.frontmatter == {} and note.title == "Real"


def test_heading_paths_and_line_ranges():
    text = "---\nx: 1\n---\nintro\n\n# A\n\n## A1\ntext a1\n\n## A2\ntext a2\n\n# B\ntext b\n"
    chunks = chunk_note(parse("n.md", text), text, words, max_tokens=6)
    check_ranges(text, chunks)
    assert [c.heading_path for c in chunks] == [[], ["A", "A1"], ["A", "A2"], ["B"]]
    assert chunks[1].text.startswith("# A\n\n## A1")  # the empty "# A" travels with its child
    assert chunks[0].line_start == 4
    assert chunks[1].title_prefix == "A > A1"


def test_small_siblings_merge_up_to_budget():
    text = "# T\n\n## A\none\n\n## B\ntwo\n\n## C\nthree\n"
    chunks = chunk_note(parse("n.md", text), text, words, max_tokens=400)
    assert len(chunks) == 1 and chunks[0].heading_path == ["T"]
    check_ranges(text, chunks)


def test_unrelated_sections_do_not_merge():
    text = "# X\n## A\none\n# Y\n## B\ntwo\n"
    chunks = chunk_note(parse("n.md", text), text, words, max_tokens=400)
    assert [c.heading_path for c in chunks] == [["X", "A"], ["Y", "B"]]


def test_large_section_windows_with_overlap_and_atomic_blocks():
    paras = "\n\n".join(f"para {i} " + "w " * 3 for i in range(20))
    table = "| a | b |\n|---|---|\n" + "\n".join(f"| {i} | x y z |" for i in range(15))
    fence = "```py\n" + "\n".join(f"x{i} = {i} + 1" for i in range(20)) + "\n```"
    text = f"# Big\n\n{paras}\n\n{table}\n\n{fence}\n\n- item one two\n- item three four\n"
    chunks = chunk_note(parse("n.md", text), text, words, max_tokens=30, overlap=0.12)
    check_ranges(text, chunks)
    assert len(chunks) > 3
    # Windows overlap at block boundaries.
    assert any(b.line_start <= a.line_end for a, b in zip(chunks, chunks[1:], strict=False))
    # The table and the fence are each inside one chunk, never cut.
    assert any(table in c.text for c in chunks)
    assert any(fence in c.text for c in chunks)
    # Every non-atomic chunk respects the budget.
    for c in chunks:
        if table not in c.text and fence not in c.text:
            assert words(c.text) <= 30


def test_crlf_offsets():
    text = "# A\r\nline one\r\n\r\n# B\r\nline two\r\n"
    chunks = chunk_note(parse("n.md", text), text, words, max_tokens=4)
    check_ranges(text, chunks)
    assert [c.line_start for c in chunks] == [1, 4]


def test_chunk_hash_is_text_only():
    text = "# A\nsame body\n"
    a = chunk_note(parse("x.md", text), text, words)[0]
    b = chunk_note(
        parse("y.md", "---\ntitle: Other\n---\n" + text), "---\ntitle: Other\n---\n" + text, words
    )[0]
    assert a.chunk_hash == b.chunk_hash and a.title_prefix != b.title_prefix
    assert a.embed_text == "A\n\n# A\nsame body"


def test_folder_joins_the_prefix_but_not_the_hash():
    text = "# Vision\nA deck-building roguelite in a kitchen.\n"
    root = chunk_note(parse("Vision.md", text), text, words)[0]
    nested = chunk_note(
        parse("Cooking Rougelite/Vision.md", text), text, words, folder="Cooking Rougelite"
    )[0]
    deep = chunk_note(parse("A/B/Vision.md", text), text, words, folder="A/B")[0]
    assert root.title_prefix == "Vision"
    assert nested.title_prefix == "Cooking Rougelite / Vision"
    assert deep.title_prefix == "A / B / Vision"
    assert nested.embed_text.startswith("Cooking Rougelite / Vision\n\n")
    assert nested.chunk_hash == root.chunk_hash
