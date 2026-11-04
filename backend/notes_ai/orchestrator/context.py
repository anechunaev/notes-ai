"""Context budget and session summaries (§2.8, §5.1).

Token counts are estimated from characters (`CHARS_PER_TOKEN`, conservative for the chat model's
tokenizer); the budget is `context_budget_ratio × num_ctx` for the conversation history.

Before a new run, `Summarizer.plan` decides what history the run gets:
- the verbatim window is the last `history_turns` turns, shrunk (down to `history_min_turns`)
  while it is over budget;
- the turns before the window that the session summary doesn't cover yet are folded into it
  with one `summary_model` call (a `summarize` step), stored in `sessions.summary` with
  `summary_upto_message_id`.
A failed summary call keeps the previous summary: the run goes on without the newest turns.
"""

import asyncio
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from notes_ai.core.config import Settings
from notes_ai.core.retry import RetryPolicy, retrying
from notes_ai.obs.logging import get_logger

log = get_logger(__name__)

CHARS_PER_TOKEN = 3.5
SUMMARY_INPUT_SHARE = 0.5  # of the history budget, for the transcript a summary call reads


def estimate_tokens(text_: str) -> int:
    return int(len(text_) / CHARS_PER_TOKEN) + 1


def clip(text_: str, max_chars: int) -> str:
    if len(text_) <= max_chars:
        return text_
    return f"{text_[:max_chars]}\n[… {len(text_) - max_chars} more characters clipped]"


def message_chars(messages: list[BaseMessage]) -> int:
    return sum(len(m.text) for m in messages)


@dataclass(frozen=True)
class ContextPlan:
    summary: str
    history_turns: int | None  # None: the configured default fits


@dataclass(frozen=True)
class _Turn:
    messages: list[Any]  # rows: id, role, content

    @property
    def chars(self) -> int:
        return sum(len(m.content or "") for m in self.messages)

    @property
    def last_id(self) -> UUID:
        return self.messages[-1].id


def _turns(rows: list[Any]) -> list[_Turn]:
    turns: list[_Turn] = []
    for row in rows:
        if row.role == "user" or not turns:
            turns.append(_Turn([row]))
        else:
            turns[-1].messages.append(row)
    return turns


def transcript(turns: list[_Turn], max_chars: int) -> str:
    lines = [f"{m.role}: {m.content}" for t in turns for m in t.messages]
    body = "\n\n".join(lines)
    # Keep the newest part when it doesn't fit: it is what the summary lacks.
    return body if len(body) <= max_chars else f"[…]\n{body[-max_chars:]}"


class Summarizer:
    def __init__(
        self,
        engine: AsyncEngine,
        settings: Settings,
        model: BaseChatModel | None,
        model_name: str,
        recorder: Any,
        retry: RetryPolicy,
    ):
        self.engine = engine
        self.settings = settings
        self.model = model
        self.model_name = model_name
        self.recorder = recorder
        self.retry = retry

    @property
    def budget_chars(self) -> int:
        s = self.settings
        return int(s.num_ctx * s.context_budget_ratio * CHARS_PER_TOKEN)

    async def plan(self, session_id: UUID, run_id: UUID, trigger_id: UUID) -> ContextPlan:
        s = self.settings
        async with self.engine.connect() as conn:
            session = (
                await conn.execute(
                    text("SELECT summary, summary_upto_message_id FROM sessions WHERE id = :id"),
                    {"id": session_id},
                )
            ).first()
            rows = (
                await conn.execute(
                    text(
                        """
                        SELECT id, role, content FROM messages
                        WHERE session_id = :sid AND role IN ('user', 'assistant')
                          AND status = 'done' AND id <> :trigger
                          AND created_at <= (SELECT created_at FROM messages WHERE id = :trigger)
                        ORDER BY created_at, id
                        """
                    ),
                    {"sid": session_id, "trigger": trigger_id},
                )
            ).all()
        summary = (session.summary if session else None) or ""
        upto = session.summary_upto_message_id if session else None
        turns = _turns(rows)
        # The graph's window counts the current turn too.
        window = max(1, s.history_turns - 1)
        min_window = max(0, s.history_min_turns - 1)
        budget = self.budget_chars - len(summary)
        while window > min_window and sum(t.chars for t in turns[-window:]) > budget:
            window -= 1
        start = 0  # the first turn the summary doesn't cover
        if upto is not None:
            ids = [t.last_id for t in turns]
            start = ids.index(upto) + 1 if upto in ids else 0
        older = turns[start : max(start, len(turns) - window)]
        history_turns = window + 1 if window + 1 < s.history_turns else None
        if not older or self.model is None:
            return ContextPlan(summary, history_turns)
        new = await self._summarize(run_id, summary, older)
        if new is None:
            return ContextPlan(summary, history_turns)
        async with self.engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE sessions SET summary = :s, summary_upto_message_id = :upto "
                    "WHERE id = :id"
                ),
                {"s": new, "upto": older[-1].last_id, "id": session_id},
            )
        return ContextPlan(new, history_turns)

    async def _summarize(self, run_id: UUID, previous: str, turns: list[_Turn]) -> str | None:
        from notes_ai.agent.prompts import prompt

        max_chars = int(self.budget_chars * SUMMARY_INPUT_SHARE)
        quoted = (
            f"<transcript>\nPrevious summary: {previous or '(none)'}\n\n"
            f"New turns:\n{transcript(turns, max_chars)}\n</transcript>"
        )
        messages = [SystemMessage(prompt("summarize")), HumanMessage(quoted)]
        timeout = self.settings.router_timeout.total_seconds()
        step_input = {"turns": len(turns), "previous_chars": len(previous)}
        async with self.recorder.step(str(run_id), "summarize", "summarize", step_input) as step:
            step.model = self.model_name
            try:
                reply = await retrying(
                    lambda: asyncio.wait_for(self.model.ainvoke(messages), timeout),
                    self.retry,
                    what="summary",
                )
            except Exception as exc:
                log.warning("context.summary_failed", error=str(exc)[:200])
                step.decision = {"outcome": "failed", "error": str(exc)[:300]}
                return None
            step.add_usage(
                getattr(reply, "usage_metadata", None), getattr(reply, "response_metadata", None)
            )
            summary = reply.text.strip()
            step.output = summary
            step.decision = {"outcome": "ok" if summary else "empty"}
        return summary or None
