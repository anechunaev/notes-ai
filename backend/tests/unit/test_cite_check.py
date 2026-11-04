"""cite_check (§2.7): citations must point into the run's evidence; others are stripped."""

from notes_ai.agent.cite_check import check, citations, is_not_found, needs_regeneration

EVIDENCE = [
    {
        "chunk_id": f"c{n}",
        "note_id": f"n{n}",
        "path": f"Notes/{n}.md",
        "title": f"Note {n}",
        "heading_path": ["H"],
        "line_start": n * 10,
        "line_end": n * 10 + 5,
        "chunk_hash": f"h{n}",
        "text": "...",
        "score": 1.0,
    }
    for n in (1, 2, 3)
]


def test_valid_citations_are_kept():
    r = check("A roguelike [1]. A puzzle game [3][2].", 3)
    assert r.answer == "A roguelike [1]. A puzzle game [3][2]."
    assert r.cited == [1, 3, 2]
    assert not r.repaired


def test_invalid_citations_are_stripped():
    r = check("Real idea [2]. Invented one [7]. Zero [0].", 3)
    assert r.answer == "Real idea [2]. Invented one. Zero."
    assert r.cited == [2]
    assert r.removed == [7, 0]
    assert r.repaired


def test_grouped_markers_keep_only_valid_numbers():
    r = check("Both [1, 9, 1, 3] agree.", 3)
    assert r.answer == "Both [1][3] agree."
    assert r.removed == [9]


def test_no_evidence_strips_every_marker():
    r = check("You wrote about it [1].", 0)
    assert r.answer == "You wrote about it."
    assert r.cited == [] and r.repaired


def test_links_and_footnotes_are_not_markers():
    text = "See [1](https://example.com) and note[^1] and a list [a]."
    r = check(text, 0)
    assert r.answer == text
    assert not r.repaired


def test_citations_map_numbers_to_chunks_with_line_ranges():
    r = check("x [3] y [1] z [3]", 3)
    out = citations(r, EVIDENCE)
    assert [c["n"] for c in out] == [1, 3]
    assert out[1] == {
        "n": 3,
        "chunk_id": "c3",
        "note_id": "n3",
        "path": "Notes/3.md",
        "title": "Note 3",
        "heading_path": ["H"],
        "line_start": 30,
        "line_end": 35,
        "chunk_hash": "h3",
    }


def test_regeneration_needed_only_for_uncited_retrieval_answers():
    uncited = check("You have three game ideas.", 3)
    assert needs_regeneration("retrieve", 3, uncited)
    assert not needs_regeneration("chat", 3, uncited)
    assert not needs_regeneration("retrieve", 0, uncited)
    assert not needs_regeneration("retrieve", 3, check("Yes [1].", 3))
    assert not needs_regeneration("retrieve", 3, check("I couldn't find notes about that.", 3))


def test_not_found_phrasings():
    assert is_not_found("I could not find anything")
    assert is_not_found("There are no notes on that.")
    assert is_not_found("Я не нашёл заметок об этом")
    assert not is_not_found("You noted three ideas.")


def test_native_gpt_oss_markers_are_normalized():
    r = check("It's in `Projects/Game Ideas.md`【1】 and【2†L4-L9】, not【7】.", 3)
    assert r.answer == "It's in `Projects/Game Ideas.md`[1] and[2], not."
    assert r.cited == [1, 2] and r.removed == [7]
