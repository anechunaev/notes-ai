"""VaultFS writes: atomic replace, no-clobber create and move, trash and restore, the guard."""

import os
import stat

import pytest

from notes_ai.core.errors import ErrorCode, NotesAIError
from notes_ai.core.hashing import sha256_bytes
from notes_ai.policy.scope import Scope
from notes_ai.vault.fs import TMP_DIR, TRASH_DIR, VaultFS


@pytest.fixture
def vault(tmp_path):
    root = tmp_path / "vault"
    (root / "Lists").mkdir(parents=True)
    (root / "Lists" / "Shopping.md").write_text("# Shopping\n- milk\n")
    return VaultFS(root, ["Private/**"], max_note_bytes=1000)


def code(exc_info) -> ErrorCode:
    return exc_info.value.code


def test_write_replaces_atomically_and_keeps_mode(vault):
    path = vault.root / "Lists" / "Shopping.md"
    os.chmod(path, 0o640)
    note = vault.write("Lists/Shopping.md", b"# Shopping\n| item |\n")
    assert path.read_bytes() == b"# Shopping\n| item |\n"
    assert note.content_hash == sha256_bytes(b"# Shopping\n| item |\n")
    assert stat.S_IMODE(path.stat().st_mode) == 0o640
    assert list((vault.root / TMP_DIR).iterdir()) == []  # no temp file left behind


def test_write_requires_existing_note_and_size_limit(vault):
    with pytest.raises(NotesAIError) as e:
        vault.write("Lists/Nope.md", b"x")
    assert code(e) == ErrorCode.NOT_FOUND
    with pytest.raises(NotesAIError) as e:
        vault.write("Lists/Shopping.md", b"x" * 1001)
    assert code(e) == ErrorCode.TOO_LARGE


def test_create_makes_folders_and_never_clobbers(vault):
    note = vault.create("Ideas/Games/New.md", b"# New\n")
    assert note.path == "Ideas/Games/New.md"
    assert (vault.root / "Ideas/Games/New.md").read_bytes() == b"# New\n"
    with pytest.raises(NotesAIError) as e:
        vault.create("Lists/Shopping.md", b"overwrite!")
    assert code(e) == ErrorCode.EXISTS
    assert (vault.root / "Lists/Shopping.md").read_text() == "# Shopping\n- milk\n"


@pytest.mark.parametrize(
    "path",
    ["../escape.md", "/etc/passwd.md", "Private/secret.md", ".obsidian/x.md", "notes.txt"],
)
def test_writes_go_through_the_guard(vault, path):
    with pytest.raises(NotesAIError) as e:
        vault.create(path, b"x")
    assert code(e) in (ErrorCode.INVALID_ARGS, ErrorCode.FORBIDDEN)


def test_scope_applies_to_writes(vault):
    scope = Scope(("Ideas/**",))
    with pytest.raises(NotesAIError) as e:
        vault.write("Lists/Shopping.md", b"x", scope)
    assert code(e) == ErrorCode.FORBIDDEN
    with pytest.raises(NotesAIError):
        vault.move("Lists/Shopping.md", "Ideas/Shopping.md", scope)


def test_move_never_clobbers(vault):
    vault.create("Lists/Other.md", b"other\n")
    with pytest.raises(NotesAIError) as e:
        vault.move("Lists/Shopping.md", "Lists/Other.md")
    assert code(e) == ErrorCode.EXISTS
    assert vault.move("Lists/Shopping.md", "Archive/Shopping.md") == "Archive/Shopping.md"
    assert not (vault.root / "Lists/Shopping.md").exists()
    assert (vault.root / "Archive/Shopping.md").read_text() == "# Shopping\n- milk\n"


def test_trash_and_restore_with_collision(vault):
    trash_rel = vault.trash("Lists/Shopping.md")
    assert trash_rel.startswith(f"{TRASH_DIR}/") and trash_rel.endswith("/Lists/Shopping.md")
    assert not (vault.root / "Lists/Shopping.md").exists()
    assert vault.read_trash(trash_rel) == b"# Shopping\n- milk\n"
    # Someone created a new note at the old path meanwhile: restore next to it.
    vault.create("Lists/Shopping.md", b"new list\n")
    assert vault.restore(trash_rel, "Lists/Shopping.md") == "Lists/Shopping (restored).md"
    assert (vault.root / "Lists/Shopping (restored).md").read_text() == "# Shopping\n- milk\n"
    assert (vault.root / "Lists/Shopping.md").read_text() == "new list\n"
    with pytest.raises(NotesAIError) as e:
        vault.restore(trash_rel, "Lists/Shopping.md")
    assert code(e) == ErrorCode.NOT_FOUND


def test_restore_only_reads_from_the_trash(vault):
    with pytest.raises(NotesAIError):
        vault.restore("Lists/Shopping.md", "Lists/Copy.md")
    with pytest.raises(NotesAIError):
        vault.restore(f"{TRASH_DIR}/../../Lists/Shopping.md", "Lists/Copy.md")


def test_ingest_ignores_app_dirs(vault):
    vault.trash("Lists/Shopping.md")
    assert [s.path for s in vault.walk()] == []
