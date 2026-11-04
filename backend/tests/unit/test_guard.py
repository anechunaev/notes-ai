import os

import pytest

from notes_ai.core.errors import ErrorCode, NotesAIError
from notes_ai.policy.scope import Scope, glob_to_regex, matches_any
from notes_ai.vault.fs import VaultFS
from notes_ai.vault.guard import normalize, resolve


@pytest.fixture
def vault(tmp_path):
    root = tmp_path / "vault"
    (root / "Notes").mkdir(parents=True)
    (root / "Notes" / "a.md").write_text("# A\n")
    (root / "Private").mkdir()
    (root / "Private" / "secret.md").write_text("# S\n")
    (root / ".obsidian").mkdir()
    (root / ".obsidian" / "x.md").write_text("")
    (tmp_path / "outside.md").write_text("# outside\n")
    return root


def code_of(fn, *args, **kwargs) -> ErrorCode:
    with pytest.raises(NotesAIError) as exc:
        fn(*args, **kwargs)
    return exc.value.code


@pytest.mark.parametrize(
    "path",
    ["/etc/passwd.md", "../outside.md", "Notes/../../outside.md", "a\x00.md", "a\nb.md", "", "  ",
     "C:/x.md", "\\\\server\\x.md"],
)  # fmt: skip
def test_rejects_traversal_and_bad_input(vault, path):
    assert code_of(resolve, vault, path, []) in (ErrorCode.INVALID_ARGS, ErrorCode.FORBIDDEN)


def test_normalizes_harmless_forms(vault):
    assert normalize("./Notes//a.md") == "Notes/a.md"
    assert normalize("Notes\\a.md") == "Notes/a.md"
    rel, abs_path = resolve(vault, "Notes/a.md", [])
    assert rel == "Notes/a.md" and abs_path == vault.resolve() / "Notes" / "a.md"


@pytest.mark.parametrize("path", ["Notes/a.txt", ".obsidian/x.md", "Notes/.hidden.md", ".git/a.md"])
def test_rejects_ignored_and_non_markdown(vault, path):
    assert code_of(resolve, vault, path, []) == ErrorCode.FORBIDDEN


def test_exclude_globs_and_scope(vault):
    assert code_of(resolve, vault, "Private/secret.md", ["Private/**"]) == ErrorCode.FORBIDDEN
    scope = Scope(("**",), ("Private/**",))
    assert code_of(resolve, vault, "Private/secret.md", [], scope) == ErrorCode.FORBIDDEN
    assert resolve(vault, "Notes/a.md", [], scope)[0] == "Notes/a.md"


def test_symlink_escaping_the_vault_is_rejected(vault):
    os.symlink(vault.parent / "outside.md", vault / "Notes" / "link.md")
    os.symlink(vault.parent, vault / "Notes" / "up")
    assert code_of(resolve, vault, "Notes/link.md", []) == ErrorCode.FORBIDDEN
    assert code_of(resolve, vault, "Notes/up/outside.md", []) == ErrorCode.FORBIDDEN


def test_symlink_inside_the_vault_follows_the_target_rules(vault):
    os.symlink(vault / "Notes" / "a.md", vault / "Notes" / "alias.md")
    os.symlink(vault / "Private" / "secret.md", vault / "Notes" / "peek.md")
    assert resolve(vault, "Notes/alias.md", [])[0] == "Notes/alias.md"
    scope = Scope(("**",), ("Private/**",))
    assert code_of(resolve, vault, "Notes/peek.md", [], scope) == ErrorCode.FORBIDDEN
    assert code_of(resolve, vault, "Notes/peek.md", ["Private"]) == ErrorCode.FORBIDDEN


def test_walk_prunes_ignored_and_escaping_paths(vault):
    os.symlink(vault.parent / "outside.md", vault / "Notes" / "link.md")
    (vault / "Notes" / "pic.png").write_bytes(b"\x89PNG")
    fs = VaultFS(vault, ["Private/**"])
    assert [s.path for s in fs.walk()] == ["Notes/a.md"]


def test_read_hash_and_size_limit(vault):
    fs = VaultFS(vault, [], max_note_bytes=10)
    note = fs.read("Notes/a.md")
    assert note.text == "# A\n" and len(note.content_hash) == 64
    (vault / "Notes" / "big.md").write_text("x" * 11)
    assert code_of(fs.read, "Notes/big.md") == ErrorCode.TOO_LARGE
    assert code_of(fs.read, "Notes/missing.md") == ErrorCode.NOT_FOUND


@pytest.mark.parametrize(
    ("glob", "path", "expected"),
    [
        ("**", "a/b/c.md", True),
        ("Private/**", "Private/x.md", True),
        ("Private/**", "Private/a/b.md", True),
        ("Private/**", "PrivateNotes.md", False),
        ("Private", "Private/x.md", True),
        ("**/Private/**", "Notes/Private/x.md", True),
        ("**/Private/**", "Private/x.md", True),
        ("*.md", "a.md", True),
        ("*.md", "dir/a.md", False),
        ("Projects/*/plan.md", "Projects/2024/plan.md", True),
        ("Projects/*/plan.md", "Projects/a/b/plan.md", False),
        ("?.md", "a.md", True),
        ("a.md", "aXmd", False),
    ],
)
def test_glob_semantics(glob, path, expected):
    assert matches_any(path, [glob]) is expected, glob_to_regex(glob)
