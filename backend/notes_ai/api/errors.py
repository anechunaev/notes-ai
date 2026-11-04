"""Error envelope for REST: `{"error": {code, message, retryable}}`."""

import math

from fastapi import Request
from fastapi.responses import JSONResponse

from notes_ai.core.errors import ErrorCode, NotesAIError

STATUS = {
    ErrorCode.NOT_FOUND: 404,
    ErrorCode.EXISTS: 409,
    ErrorCode.CONFLICT: 409,
    ErrorCode.FORBIDDEN: 403,
    ErrorCode.INVALID_ARGS: 400,
    ErrorCode.TOO_LARGE: 413,
    ErrorCode.TIMEOUT: 504,
    ErrorCode.UPSTREAM_UNAVAILABLE: 503,
    ErrorCode.RATE_LIMITED: 429,
}


class ApiError(Exception):
    """HTTP-only failures that aren't tool error codes (auth, CSRF, throttling)."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def error_body(code: str, message: str, retryable: bool = False) -> dict:
    return {"error": {"code": code, "message": message, "retryable": retryable}}


async def handle_notes_error(_: Request, exc: NotesAIError) -> JSONResponse:
    headers = {"retry-after": str(math.ceil(exc.retry_after))} if exc.retry_after else None
    return JSONResponse({"error": exc.to_dict()}, STATUS.get(exc.code, 500), headers=headers)


async def handle_api_error(_: Request, exc: ApiError) -> JSONResponse:
    return JSONResponse(error_body(exc.code, exc.message), exc.status)
