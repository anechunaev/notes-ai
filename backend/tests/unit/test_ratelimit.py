import asyncio
from uuid import uuid4

import pytest

from notes_ai.core.config import Settings
from notes_ai.core.errors import ErrorCode, NotesAIError
from notes_ai.policy.clients import TOKEN_PREFIX, new_token, token_hash, validate_grants
from notes_ai.policy.ratelimit import Limits, TokenBucket
from notes_ai.sessions.bus import TRANSIENT_MAX_CHARS, _coalesce


def test_bucket_bursts_then_refills_per_key():
    now = [0.0]
    bucket = TokenBucket(2, per=60, clock=lambda: now[0])
    assert bucket.try_take("a") == 0 and bucket.try_take("a") == 0
    assert bucket.try_take("a") == pytest.approx(30)  # one token per 30 s
    assert bucket.try_take("b") == 0  # other clients are unaffected
    now[0] = 30
    assert bucket.try_take("a") == 0


def test_limits_raise_rate_limited():
    limits = Limits(Settings(rate_chat_per_min=1))
    cid = uuid4()
    limits.check("chat", cid)
    with pytest.raises(NotesAIError) as exc:
        limits.check("chat", cid)
    assert exc.value.code == ErrorCode.RATE_LIMITED and exc.value.retryable


async def test_run_slots_cap_per_client_and_globally():
    limits = Limits(Settings(max_runs_per_client=1, max_runs_global=2))
    a, b, c = uuid4(), uuid4(), uuid4()
    async with limits.run_slot(a):
        blocked = asyncio.create_task(_enter(limits, a))
        await asyncio.sleep(0.01)
        assert not blocked.done()  # a's second run waits
        async with limits.run_slot(b):
            other = asyncio.create_task(_enter(limits, c))
            await asyncio.sleep(0.01)
            assert not other.done()  # global cap of 2 reached
        await asyncio.wait_for(other, 1)
    await asyncio.wait_for(blocked, 1)


async def _enter(limits, cid):
    async with limits.run_slot(cid):
        pass


def test_tokens_and_grant_validation():
    token = new_token()
    assert token.startswith(TOKEN_PREFIX) and len(token) > 40
    assert token_hash(token) == token_hash(f" {token}\n") != token_hash(new_token())
    validate_grants(["read", "create"], {"modify": "auto", "create": "approve"})
    for scopes, overrides in ((["root"], None), (None, {"destructive": "auto"}),
                              (None, {"modify": "maybe"})):  # fmt: skip
        with pytest.raises(NotesAIError):
            validate_grants(scopes, overrides)


def test_transient_deltas_coalesce_into_notify_sized_pieces():
    d = {"run_id": "r", "message_id": "m"}
    events = [{"type": "message.delta", "payload": {**d, "delta": w}} for w in ("a", "b", "c")]
    events.append({"type": "message.reset", "payload": d})
    events.append(
        {"type": "message.delta", "payload": {**d, "delta": "x" * (TRANSIENT_MAX_CHARS + 5)}}
    )
    out = _coalesce(events)
    assert [e["type"] for e in out] == [
        "message.delta",
        "message.reset",
        "message.delta",
        "message.delta",
    ]
    assert out[0]["payload"]["delta"] == "abc"
    assert (
        len(out[2]["payload"]["delta"]) == TRANSIENT_MAX_CHARS
        and len(out[3]["payload"]["delta"]) == 5
    )
