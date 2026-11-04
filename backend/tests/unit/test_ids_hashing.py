from notes_ai.core.hashing import args_hash, canonical_json
from notes_ai.core.ids import uuid7


def test_uuid7_version_and_variant():
    u = uuid7()
    assert u.version == 7
    assert u.variant == "specified in RFC 4122"


def test_uuid7_monotonic():
    ids = [uuid7() for _ in range(5000)]
    assert ids == sorted(ids)
    assert len(set(ids)) == len(ids)


def test_args_hash_is_order_independent():
    assert canonical_json({"b": 1, "a": "é"}) == '{"a":"é","b":1}'
    assert args_hash("edit_note", {"path": "a.md", "base_hash": "x"}) == args_hash(
        "edit_note", {"base_hash": "x", "path": "a.md"}
    )
    assert args_hash("edit_note", {"path": "a.md"}) != args_hash("move_note", {"path": "a.md"})
