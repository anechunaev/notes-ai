"""The act loop with a scripted tool-calling model and a fake tool backend: one call per turn,
approval interrupt/resume, evidence numbering, step cap, repeated failures, repair, streaming."""

import json
from typing import Any
from uuid import UUID, uuid4

import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, ToolMessage
from langchain_core.outputs import ChatGenerationChunk
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from notes_ai.agent.graph import STEP_LIMIT_TEXT, AgentDeps, build_graph, run_input
from notes_ai.core.errors import ErrorCode, NotesAIError
from notes_ai.orchestrator.models import Models
from notes_ai.policy.scope import Scope
from notes_ai.tools.base import err, ok
from notes_ai.tools.runner import RunContext, ToolOutcome
from tests.unit.test_graph import StubSearcher, fake

ACT = '{"route": "act"}'


class ToolChat(GenericFakeChatModel):
    """Replays scripted AIMessages; tool calls are streamed as tool_call_chunks like a real
    provider. `bind_tools` returns the model itself."""

    def bind_tools(self, tools, **kwargs):
        return self

    async def _astream(self, messages, stop=None, run_manager=None, **kwargs):
        message = next(self.messages)
        if message.content:
            for word in str(message.content).split(" "):
                yield ChatGenerationChunk(message=AIMessageChunk(content=word + " "))
        for i, call in enumerate(message.tool_calls):
            yield ChatGenerationChunk(
                message=AIMessageChunk(
                    content="",
                    tool_call_chunks=[
                        {
                            "name": call["name"],
                            "args": json.dumps(call["args"]),
                            "id": call["id"],
                            "index": i,
                        }
                    ],
                )
            )
        for i, bad in enumerate(message.invalid_tool_calls):
            yield ChatGenerationChunk(
                message=AIMessageChunk(
                    content="",
                    tool_call_chunks=[
                        {"name": bad["name"], "args": bad["args"], "id": bad["id"], "index": i}
                    ],
                )
            )


def call(name: str, **args: Any) -> dict[str, Any]:
    return {"name": name, "args": args, "id": f"call-{uuid4().hex[:8]}", "type": "tool_call"}


def says(text: str = "", *calls: dict[str, Any]) -> AIMessage:
    return AIMessage(text, tool_calls=list(calls))


class FakeTools:
    def __init__(self, script: dict[str, Any] | None = None):
        self.script = script or {}
        self.calls: list[tuple[str, dict[str, Any], RunContext]] = []
        self.resolved: list[UUID] = []

    async def execute(self, rc, name, raw_args):
        self.calls.append((name, raw_args, rc))
        handler = self.script.get(name)
        if callable(handler):
            return handler(rc, raw_args)
        return ToolOutcome(name, ok({}), "h")

    async def resolve(self, rc, approval_id):
        self.resolved.append(approval_id)
        data = {"path": "Lists/Shopping.md", "change_id": "c-del", "trashed": True}
        return ToolOutcome(
            "delete_note", ok(data), "h", change={"tool": "delete_note", "change_id": "c-del",
                                                    "path": "Lists/Shopping.md"},
            counts_write=True, hashes={"Lists/Shopping.md": None},
        )  # fmt: skip


SEARCH_HIT = {
    "chunk_id": str(uuid4()),
    "note_id": str(uuid4()),
    "path": "Lists/Shopping.md",
    "title": "Shopping",
    "heading_path": ["Shopping"],
    "line_start": 1,
    "line_end": 3,
    "text": "- milk\n- eggs",
    "score": 1.0,
    "chunk_hash": "ch",
    "via": "search",
}


def search_outcome(rc, args):
    return ToolOutcome(
        "search_notes", ok({"chunks": [SEARCH_HIT], "degraded": []}), "s", evidence=[SEARCH_HIT]
    )


def read_outcome(rc, args):
    data = {
        "path": "Lists/Shopping.md",
        "content_hash": "f" * 64,
        "total_lines": 3,
        "line_start": 1,
        "line_end": 3,
        "lines": ["# Shopping", "- milk", "- eggs"],
        "chunks": [SEARCH_HIT],
    }
    out = ToolOutcome("read_note", ok(data), "r", evidence=[SEARCH_HIT])
    out.hashes["Lists/Shopping.md"] = "f" * 64
    return out


def make(chat, tools, router=None, max_steps=12):
    models = Models(chat=chat, router=router or fake(ACT), utility=fake(), chat_name="fake")
    deps = AgentDeps(models, StubSearcher(), tools=tools, max_steps=max_steps)
    return build_graph(deps, InMemorySaver())


async def drive(graph, payload, thread="t"):
    config = {"configurable": {"thread_id": thread}}
    events: list[Any] = []
    async for mode, data in graph.astream(payload, config, stream_mode=["custom", "updates"]):
        if mode == "custom":
            events.append(data)
    return await graph.aget_state(config), events


def start(text="delete my shopping list"):
    return run_input(
        text, message_id=str(uuid4()), run_id=None, scope=Scope.owner(), session_id=None
    )


async def test_create_runs_and_the_answer_cites_tool_evidence():
    chat = ToolChat(messages=iter([
        says("", call("search_notes", query="brainstorm")),
        says("", call("create_note", path="Ideas/Games.md", content="# Games")),
        says("Saved it as Ideas/Games.md, building on your list [1]."),
    ]))  # fmt: skip
    created = {"tool": "create_note", "change_id": "c1", "path": "Ideas/Games.md"}
    tools = FakeTools({
        "search_notes": search_outcome,
        "create_note": lambda rc, a: ToolOutcome(
            "create_note", ok({"path": "Ideas/Games.md", "change_id": "c1", "content_hash": "x"}),
            "c", change=created, counts_write=True,
        ),
    })  # fmt: skip
    snapshot, events = await drive(make(chat, tools), start("save this as a note"))
    values = snapshot.values
    assert not snapshot.interrupts
    assert [c[0] for c in tools.calls] == ["search_notes", "create_note"]
    assert values["route"] == "act"
    assert values["changes"] == [created]
    assert values["write_count"] == 1
    assert values["answer"].startswith("Saved it")
    assert [c["n"] for c in values["citations"]] == [1]
    tool_texts = [m.content for m in values["messages"] if isinstance(m, ToolMessage)]
    assert "[1] Lists/Shopping.md#Shopping (L1–L3)" in tool_texts[0]
    assert "Created Ideas/Games.md" in tool_texts[1]
    # The answer streamed; tool-calling turns had no text.
    assert "".join(e.get("delta", "") for e in events).startswith("Saved it")


async def test_delete_interrupts_for_approval_then_resumes():
    approval_id = str(uuid4())
    chat = ToolChat(messages=iter([
        says("", call("read_note", path="Lists/Shopping.md")),
        says("", call("delete_note", path="Lists/Shopping.md", base_hash="f" * 64)),
        says("Deleted Lists/Shopping.md (it's in the trash)."),
    ]))  # fmt: skip
    tools = FakeTools({
        "read_note": read_outcome,
        "delete_note": lambda rc, a: ToolOutcome(
            "delete_note", ok({"status": "waiting_approval"}), "d",
            approval={"id": approval_id}, counts_write=True,
        ),
    })  # fmt: skip
    graph = make(chat, tools)
    snapshot, _ = await drive(graph, start())
    assert snapshot.interrupts and snapshot.interrupts[0].value["approval_id"] == approval_id
    assert snapshot.values["pending"]["tool"] == "delete_note"
    # The base_hash came from read_note in this run: the backend sees it as read.
    assert tools.calls[1][2].read_hashes == {"Lists/Shopping.md": "f" * 64}
    assert tools.resolved == []

    snapshot, _ = await drive(
        graph, Command(resume={"approval_id": approval_id, "status": "approved"})
    )
    values = snapshot.values
    assert not snapshot.interrupts
    assert tools.resolved == [UUID(approval_id)]
    assert values["pending"] is None
    assert values["changes"][0]["change_id"] == "c-del"
    assert values["answer"].startswith("Deleted")
    # read_hashes forgets a trashed note.
    assert "Lists/Shopping.md" not in values["read_hashes"]
    # Every tool call got exactly one tool message.
    calls = [c["id"] for m in values["messages"] if isinstance(m, AIMessage) for c in m.tool_calls]
    answered = [m.tool_call_id for m in values["messages"] if isinstance(m, ToolMessage)]
    assert sorted(calls) == sorted(answered)


async def test_only_the_first_tool_call_runs():
    chat = ToolChat(messages=iter([
        says("", call("search_notes", query="a"), call("delete_note", path="x.md", base_hash="f")),
        says("Done."),
    ]))  # fmt: skip
    tools = FakeTools({"search_notes": search_outcome})
    snapshot, _ = await drive(make(chat, tools), start())
    assert [c[0] for c in tools.calls] == ["search_notes"]
    texts = [m.content for m in snapshot.values["messages"] if isinstance(m, ToolMessage)]
    assert any(t.startswith("Not run") for t in texts)


async def test_step_cap_stops_and_asks_to_continue():
    chat = ToolChat(
        messages=iter([says("", call("search_notes", query=f"q{i}")) for i in range(10)])
    )
    tools = FakeTools({"search_notes": search_outcome})
    snapshot, _ = await drive(make(chat, tools, max_steps=3), start())
    assert len(tools.calls) == 3
    assert snapshot.values["answer"] == STEP_LIMIT_TEXT.format(n=3)


async def test_identical_failure_twice_ends_the_run():
    failing = call("edit_note", path="a.md", base_hash="f" * 64, new_content="x")
    chat = ToolChat(messages=iter([says("", failing), says("", failing), says("never reached")]))
    error = NotesAIError(ErrorCode.CONFLICT, "a.md changed since it was read")
    tools = FakeTools({"edit_note": lambda rc, a: ToolOutcome("edit_note", err(error), "same")})
    snapshot, _ = await drive(make(chat, tools), start("edit a"))
    assert len(tools.calls) == 2
    assert "failed twice" in snapshot.values["answer"]


async def test_invalid_tool_call_gets_one_repair_then_fails():
    bad = AIMessage(
        "",
        invalid_tool_calls=[
            {
                "name": "edit_note",
                "args": "not json",
                "id": "b1",
                "error": None,
                "type": "invalid_tool_call",
            }
        ],
    )
    chat = ToolChat(messages=iter([bad, bad]))
    with pytest.raises(NotesAIError) as e:
        await drive(make(chat, FakeTools()), start())
    assert e.value.code == ErrorCode.INVALID_TOOL_CALL

    chat = ToolChat(messages=iter([bad, says("Which note do you mean?")]))
    snapshot, _ = await drive(make(chat, FakeTools()), start(), thread="t2")
    assert snapshot.values["answer"] == "Which note do you mean?"


async def test_streamed_preamble_is_reset_when_the_turn_calls_a_tool():
    chat = ToolChat(
        messages=iter([says("Let me look", call("search_notes", query="a")), says("Found it [1].")])
    )
    snapshot, events = await drive(make(chat, FakeTools({"search_notes": search_outcome})), start())
    assert {"reset": True} in events
    after_reset = events[events.index({"reset": True}) + 1 :]
    assert "".join(e.get("delta", "") for e in after_reset).strip() == "Found it [1]."


async def test_unparseable_route_falls_back_to_act():
    chat = ToolChat(messages=iter([says("Hello.")]))
    graph = make(chat, FakeTools(), router=fake("not json"))
    snapshot, _ = await drive(graph, start("hm"))
    assert snapshot.values["route"] == "act"
