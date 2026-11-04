"""Every tool the agent (and, in M4, MCP) can call, with its tier and input schema (§2.5)."""

from typing import Any

from notes_ai.tools import read, write
from notes_ai.tools.base import ToolSpec

TOOLS: dict[str, ToolSpec] = {
    spec.name: spec
    for spec in (
        ToolSpec(
            "search_notes",
            "read",
            read.SearchNotesArgs,
            "Search the user's notes. Returns numbered passages you can cite as [n].",
        ),
        ToolSpec(
            "read_note",
            "read",
            read.ReadNoteArgs,
            "Read one note with line numbers. Returns its content_hash, which edit_note and "
            "delete_note require.",
        ),
        ToolSpec(
            "list_notes",
            "read",
            read.ListNotesArgs,
            "List note paths and titles, optionally in one folder or with one tag.",
        ),
        ToolSpec(
            "create_note",
            "create",
            write.CreateNoteArgs,
            "Create a new note. Fails if the path exists. Choose a clear title-like file name.",
        ),
        ToolSpec(
            "edit_note",
            "modify",
            write.EditNoteArgs,
            "Change an existing note: pass base_hash from read_note and either the complete "
            "new_content or a patch of exact find/replace pairs. The user approves a diff.",
        ),
        ToolSpec(
            "move_note",
            "modify",
            write.MoveNoteArgs,
            "Rename or move a note. Fails if new_path exists. Links to it are not rewritten.",
        ),
        ToolSpec(
            "delete_note",
            "destructive",
            write.DeleteNoteArgs,
            "Delete one note (moved to the trash; the user always approves first). Pass "
            "base_hash from read_note.",
        ),
        ToolSpec(
            "undo_change",
            "modify",
            write.UndoChangeArgs,
            "Undo a change made earlier, by its change_id.",
        ),
    )
}

READ_TOOLS = {
    "search_notes": read.search_notes,
    "read_note": read.read_note,
    "list_notes": read.list_notes,
}


def llm_tool_schemas() -> list[dict[str, Any]]:
    """OpenAI-style function definitions for `bind_tools`."""
    out = []
    for spec in TOOLS.values():
        schema = _inline_refs(spec.input_model.model_json_schema())
        out.append(
            {
                "type": "function",
                "function": {
                    "name": spec.name,
                    "description": spec.description,
                    "parameters": schema,
                },
            }
        )
    return out


def _inline_refs(schema: dict[str, Any]) -> dict[str, Any]:
    """Resolve `$ref`s into plain nested objects and drop titles: small models handle flat
    schemas better."""
    defs = schema.pop("$defs", {})

    def walk(node: Any) -> Any:
        if isinstance(node, dict):
            if "$ref" in node:
                return walk(dict(defs[node["$ref"].rsplit("/", 1)[-1]]))
            # A "title" annotation is a string; a property *named* title would be a dict.
            return {
                k: walk(v) for k, v in node.items() if not (k == "title" and isinstance(v, str))
            }
        if isinstance(node, list):
            return [walk(v) for v in node]
        return node

    return walk(schema)
