"""Owner auth for the web UI (§4.3).

One owner; the password is set once (`/auth/setup`) and stored as argon2id. Login creates a
`web_sessions` row keyed by sha256 of a random cookie token. Unsafe requests must also carry the
session's CSRF token in `X-CSRF-Token` (SameSite=Strict alone doesn't cover same-site attackers).
"""

import hmac
import secrets
import time
from collections import deque
from dataclasses import dataclass
from typing import Annotated
from uuid import UUID

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from notes_ai.api.errors import ApiError
from notes_ai.core.config import get_settings
from notes_ai.core.db import get_engine
from notes_ai.core.hashing import sha256_text
from notes_ai.core.ids import uuid7
from notes_ai.core.time import utcnow
from notes_ai.policy.clients import ALL_SCOPES, Client, web_client

COOKIE = "notes_ai_session"
CSRF_HEADER = "x-csrf-token"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
MIN_PASSWORD = 8
# Login throttle: after this many failures within the window, refuse attempts until it clears.
MAX_FAILURES = 5
FAILURE_WINDOW_S = 300

_hasher = PasswordHasher()
_failures: deque[float] = deque()

router = APIRouter(prefix="/auth", tags=["auth"])


@dataclass(frozen=True)
class Principal:
    owner_id: UUID
    session_id: str  # sha256 of the cookie token
    csrf_token: str
    client: Client


class PasswordBody(BaseModel):
    password: str = Field(min_length=1, max_length=1024)


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return _hasher.verify(password_hash, password)
    except (VerificationError, InvalidHashError):
        return False


def csrf_ok(expected: str, given: str | None) -> bool:
    return given is not None and hmac.compare_digest(expected.encode(), given.encode())


async def principal_from_token(conn: AsyncConnection, token: str | None) -> Principal | None:
    if not token:
        return None
    row = (
        await conn.execute(
            text(
                "SELECT id, owner_id, csrf_token FROM web_sessions "
                "WHERE id = :id AND expires_at > now()"
            ),
            {"id": sha256_text(token)},
        )
    ).first()
    if row is None:
        return None
    client = await web_client(conn)
    if client is None:
        return None
    return Principal(row.owner_id, row.id, row.csrf_token, client)


async def authenticated(request: Request) -> Principal:
    """Dependency: a logged-in owner; unsafe methods also need the CSRF header."""
    async with get_engine().connect() as conn:
        principal = await principal_from_token(conn, request.cookies.get(COOKIE))
    if principal is None:
        raise ApiError(401, "unauthenticated", "login required")
    if request.method not in SAFE_METHODS and not csrf_ok(
        principal.csrf_token, request.headers.get(CSRF_HEADER)
    ):
        raise ApiError(403, "csrf", "missing or invalid CSRF token")
    return principal


Owner = Annotated[Principal, Depends(authenticated)]


async def _owner_hash(conn: AsyncConnection) -> tuple[UUID, str] | None:
    row = (await conn.execute(text("SELECT id, password_hash FROM owner"))).first()
    return (row.id, row.password_hash) if row else None


async def _start_session(
    conn: AsyncConnection, owner_id: UUID, request: Request, response: Response
) -> str:
    settings = get_settings()
    token = secrets.token_urlsafe(32)
    csrf = secrets.token_urlsafe(32)
    await conn.execute(
        text(
            "INSERT INTO web_sessions (id, owner_id, csrf_token, expires_at) "
            "VALUES (:id, :owner, :csrf, :exp)"
        ),
        {
            "id": sha256_text(token),
            "owner": owner_id,
            "csrf": csrf,
            "exp": utcnow() + settings.web_session_ttl,
        },
    )
    await conn.execute(text("DELETE FROM web_sessions WHERE expires_at < now()"))
    response.set_cookie(
        COOKIE,
        token,
        max_age=int(settings.web_session_ttl.total_seconds()),
        path="/",
        httponly=True,
        samesite="strict",
        secure=request.url.scheme == "https",
    )
    return csrf


def _throttle() -> None:
    now = time.monotonic()
    while _failures and now - _failures[0] > FAILURE_WINDOW_S:
        _failures.popleft()
    if len(_failures) >= MAX_FAILURES:
        raise ApiError(429, "rate_limited", "too many failed logins; try again later")


@router.get("/me")
async def me(request: Request) -> dict:
    async with get_engine().connect() as conn:
        setup_required = await _owner_hash(conn) is None
        principal = await principal_from_token(conn, request.cookies.get(COOKIE))
    if principal is None:
        return {"authenticated": False, "setup_required": setup_required}
    return {
        "authenticated": True,
        "setup_required": False,
        "csrf_token": principal.csrf_token,
        "client_id": str(principal.client.id),
    }


@router.post("/setup")
async def setup(body: PasswordBody, request: Request, response: Response) -> dict:
    """First run only: set the owner password and create the web client."""
    if len(body.password) < MIN_PASSWORD:
        raise ApiError(400, "invalid_args", f"password must be at least {MIN_PASSWORD} characters")
    owner_id = uuid7()
    async with get_engine().begin() as conn:
        # Serialize concurrent setups; the singleton index is the final guard.
        await conn.execute(text("LOCK TABLE owner IN EXCLUSIVE MODE"))
        if await _owner_hash(conn) is not None:
            raise ApiError(409, "exists", "the owner is already set up")
        await conn.execute(
            text("INSERT INTO owner (id, password_hash) VALUES (:id, :hash)"),
            {"id": owner_id, "hash": hash_password(body.password)},
        )
        if await web_client(conn) is None:
            await conn.execute(
                text(
                    "INSERT INTO clients (id, name, kind, scopes, path_allow) "
                    "VALUES (:id, 'Web UI', 'web', :scopes, '{**}')"
                ),
                {"id": uuid7(), "scopes": list(ALL_SCOPES)},
            )
        csrf = await _start_session(conn, owner_id, request, response)
    return {"authenticated": True, "setup_required": False, "csrf_token": csrf}


@router.post("/login")
async def login(body: PasswordBody, request: Request, response: Response) -> dict:
    _throttle()
    async with get_engine().begin() as conn:
        owner = await _owner_hash(conn)
        if owner is None:
            raise ApiError(409, "setup_required", "set a password first")
        if not verify_password(owner[1], body.password):
            _failures.append(time.monotonic())
            raise ApiError(401, "invalid_credentials", "wrong password")
        if _hasher.check_needs_rehash(owner[1]):
            await conn.execute(
                text("UPDATE owner SET password_hash = :h WHERE id = :id"),
                {"h": hash_password(body.password), "id": owner[0]},
            )
        csrf = await _start_session(conn, owner[0], request, response)
    _failures.clear()
    return {"authenticated": True, "setup_required": False, "csrf_token": csrf}


@router.post("/logout")
async def logout(principal: Owner, response: Response) -> dict:
    async with get_engine().begin() as conn:
        await conn.execute(
            text("DELETE FROM web_sessions WHERE id = :id"), {"id": principal.session_id}
        )
    response.delete_cookie(COOKIE, path="/")
    return {"authenticated": False}
