"""Follow one run through a session's events until it ends or parks on an approval.

Shared by `notes-ai ask` and MCP `ask_notes`. Subscribe to the session *before* submitting, so no
event of the run is missed; events of other runs in the same session are ignored.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from notes_ai.sessions.bus import Subscription

ENDS = {"run.completed", "run.failed", "run.cancelled"}

OnEvent = Callable[[dict[str, Any]], Awaitable[None]]


@dataclass
class RunEnd:
    status: str  # completed | failed | cancelled | waiting_approval
    run_id: str | None
    answer_id: str | None = None
    approval_id: str | None = None


async def wait_for_run(
    sub: Subscription,
    *,
    message_id: str | None = None,
    run_id: str | None = None,
    on_event: OnEvent | None = None,
) -> RunEnd:
    """Wait for the run triggered by `message_id` (or the known `run_id`, e.g. after a resume)."""
    while True:
        event = await sub.queue.get()
        payload = event.get("payload") or {}
        if run_id is None:
            if event["type"] == "run.started" and payload.get("message_id") == message_id:
                run_id = payload["run_id"]
            else:
                continue
        elif payload.get("run_id") != run_id:
            continue
        if on_event is not None:
            await on_event(event)
        if event["type"] == "run.waiting":
            return RunEnd("waiting_approval", run_id, approval_id=payload.get("approval_id"))
        if event["type"] in ENDS:
            return RunEnd(payload.get("status", "failed"), run_id, payload.get("message_id"))
