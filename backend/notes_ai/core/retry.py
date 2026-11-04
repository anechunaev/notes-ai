"""Retries and deadlines for calls to the model, embedding and rerank servers (§4.1).

`retrying` retries only retryable failures (connection errors, timeouts, 5xx, and `NotesAIError`
marked retryable), with exponential backoff and full jitter. Callers use it only for idempotent
calls: write tools are never retried blindly.

`stream_with_deadlines` bounds a token stream: the first chunk must arrive within `first_token`
and the whole stream within `total`. Either deadline raises `NotesAIError(timeout)`.
"""

import asyncio
import contextlib
import random
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass

import httpx

from notes_ai.core.config import Settings
from notes_ai.core.errors import ErrorCode, NotesAIError
from notes_ai.obs.logging import get_logger

log = get_logger(__name__)


@dataclass(frozen=True)
class RetryPolicy:
    attempts: int = 3
    base_s: float = 0.5
    cap_s: float = 8.0

    @classmethod
    def from_settings(cls, settings: Settings) -> "RetryPolicy":
        return cls(
            settings.retry_attempts,
            settings.retry_base.total_seconds(),
            settings.retry_max.total_seconds(),
        )

    def delay(self, attempt: int) -> float:
        """Full jitter: uniform in [0, min(cap, base · 2^(attempt-1))]."""
        return random.uniform(0, min(self.cap_s, self.base_s * 2 ** max(0, attempt - 1)))


NO_RETRY = RetryPolicy(attempts=1)


def is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, NotesAIError):
        return exc.retryable
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code >= 500 or exc.response.status_code == 429
    if isinstance(exc, httpx.TransportError | ConnectionError | TimeoutError):
        return True
    # The Ollama client raises its own ResponseError with a status code.
    status = getattr(exc, "status_code", None)
    return isinstance(status, int) and (status >= 500 or status == 429)


def as_upstream_error(exc: BaseException, what: str) -> NotesAIError:
    """A typed error for a failed upstream call (keeps NotesAIError as is)."""
    if isinstance(exc, NotesAIError):
        return exc
    if isinstance(exc, httpx.TimeoutException | TimeoutError):
        return NotesAIError(ErrorCode.TIMEOUT, f"{what} timed out")
    if is_retryable(exc):
        return NotesAIError(ErrorCode.UPSTREAM_UNAVAILABLE, f"{what}: {exc}"[:300])
    return NotesAIError(
        ErrorCode.UPSTREAM_UNAVAILABLE, f"{what}: {type(exc).__name__}: {exc}"[:300],
        retryable=False,
    )  # fmt: skip


async def retrying[T](
    fn: Callable[[], Awaitable[T]],
    policy: RetryPolicy,
    *,
    what: str = "call",
    on_retry: Callable[[int, BaseException], None] | None = None,
) -> T:
    """Call `fn` up to `policy.attempts` times while it fails with a retryable error."""
    attempt = 1
    while True:
        try:
            return await fn()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if attempt >= policy.attempts or not is_retryable(exc):
                raise
            delay = policy.delay(attempt)
            log.warning(
                "retry", what=what, attempt=attempt, delay_s=round(delay, 2),
                error=f"{type(exc).__name__}: {exc}"[:200],
            )  # fmt: skip
            if on_retry is not None:
                on_retry(attempt, exc)
            await asyncio.sleep(delay)
            attempt += 1


async def stream_with_deadlines[T](
    stream: AsyncIterator[T], *, first_token: float, total: float, what: str = "model"
) -> AsyncIterator[T]:
    """Yield from `stream`, failing with `timeout` if the first item takes longer than
    `first_token` seconds or the whole stream longer than `total`."""
    started = time.monotonic()
    first = True
    iterator = aiter(stream)
    try:
        while True:
            budget = total - (time.monotonic() - started)
            if first:
                budget = min(budget, first_token)
            if budget <= 0:
                raise NotesAIError(ErrorCode.TIMEOUT, f"{what} took longer than {total:g} s")
            try:
                item = await asyncio.wait_for(anext(iterator), budget)
            except StopAsyncIteration:
                return
            except TimeoutError:
                limit = "first token" if first else "answer"
                raise NotesAIError(ErrorCode.TIMEOUT, f"{what}: {limit} timed out") from None
            first = False
            yield item
    finally:
        close = getattr(iterator, "aclose", None)
        if close is not None:
            with contextlib.suppress(Exception):  # the stream is being abandoned anyway
                await close()
