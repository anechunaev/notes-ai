from enum import StrEnum


class ErrorCode(StrEnum):
    NOT_FOUND = "not_found"
    EXISTS = "exists"
    CONFLICT = "conflict"
    FORBIDDEN = "forbidden"
    INVALID_ARGS = "invalid_args"
    TOO_LARGE = "too_large"
    TIMEOUT = "timeout"
    UPSTREAM_UNAVAILABLE = "upstream_unavailable"
    INVALID_TOOL_CALL = "invalid_tool_call"
    RATE_LIMITED = "rate_limited"


RETRYABLE = frozenset({ErrorCode.TIMEOUT, ErrorCode.UPSTREAM_UNAVAILABLE, ErrorCode.RATE_LIMITED})


class NotesAIError(Exception):
    def __init__(
        self,
        code: ErrorCode,
        message: str,
        *,
        retryable: bool | None = None,
        retry_after: float | None = None,
    ):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = code in RETRYABLE if retryable is None else retryable
        self.retry_after = retry_after  # seconds, for `Retry-After` (rate limits)

    def to_dict(self) -> dict[str, object]:
        return {"code": self.code.value, "message": self.message, "retryable": self.retryable}
