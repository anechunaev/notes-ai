"""Pure parts of the write tools: edit patches, diffs, rendering, argument schemas, registry."""

import pytest
from pydantic import ValidationError

from notes_ai.core.errors import ErrorCode, NotesAIError
from notes_ai.core.hashing import args_hash
from notes_ai.tools.registry import TOOLS, llm_tool_schemas
from notes_ai.tools.write import (
    EditNoteArgs,
    compute_edit,
    render_create,
    unified_diff,
)

HASH = "a" * 64


def test_patch_must_match_exactly_once():
    text = "- milk\n- eggs\n- milk powder\n"
    assert compute_edit(text, {"patch": [{"find": "eggs", "replace": "bread"}]}) == (
        "- milk\n- bread\n- milk powder\n"
    )
    with pytest.raises(NotesAIError) as e:
        compute_edit(text, {"patch": [{"find": "milk", "replace": "oat milk"}]})
    assert e.value.code == ErrorCode.INVALID_ARGS
    with pytest.raises(NotesAIError):
        compute_edit(text, {"patch": [{"find": "butter", "replace": "x"}]})


def test_patches_apply_in_order():
    out = compute_edit(
        "a b c", {"patch": [{"find": "a", "replace": "x"}, {"find": "x b", "replace": "y"}]}
    )
    assert out == "y c"


def test_edit_args_need_exactly_one_mode():
    EditNoteArgs(path="a.md", base_hash=HASH, new_content="x")
    EditNoteArgs(path="a.md", base_hash=HASH, patch=[{"find": "a", "replace": "b"}])
    with pytest.raises(ValidationError):
        EditNoteArgs(path="a.md", base_hash=HASH)
    with pytest.raises(ValidationError):
        EditNoteArgs(
            path="a.md", base_hash=HASH, new_content="x", patch=[{"find": "a", "replace": "b"}]
        )
    with pytest.raises(ValidationError):
        EditNoteArgs(path="a.md", base_hash="nothex", new_content="x")


def test_diff_counts_lines():
    diff, added, removed = unified_diff("L.md", "- a\n- b\n", "| a |\n| b |\n")
    assert diff.startswith("--- a/L.md\n+++ b/L.md\n")
    assert (added, removed) == (2, 2)


def test_render_create_with_frontmatter():
    out = render_create({"content": "# Title", "frontmatter": {"tags": ["idea"]}})
    assert out == b"---\ntags:\n- idea\n---\n\n# Title\n"


def test_args_hash_is_order_independent():
    assert args_hash("edit_note", {"path": "a", "base_hash": "b"}) == args_hash(
        "edit_note", {"base_hash": "b", "path": "a"}
    )
    assert args_hash("edit_note", {"path": "a"}) != args_hash("delete_note", {"path": "a"})


def test_registry_tiers_and_flat_schemas():
    assert TOOLS["delete_note"].tier == "destructive"
    assert TOOLS["edit_note"].tier == "modify"
    assert TOOLS["create_note"].tier == "create"
    schemas = {s["function"]["name"]: s["function"]["parameters"] for s in llm_tool_schemas()}
    assert set(schemas) == set(TOOLS)
    assert "$defs" not in str(schemas) and "$ref" not in str(schemas)
    patch = schemas["edit_note"]["properties"]["patch"]
    assert "find" in str(patch)
