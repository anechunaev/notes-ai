"""Bearer tokens for MCP clients (§4.3): random, shown once, stored as sha256, scoped, revocable.

The verifier runs on every HTTP request, so a revoked token stops working at once. Tools reload
the `Client` row themselves (scopes, paths and policy can change while a session is open).
"""

from uuid import UUID

from fastmcp.server.auth import AccessToken, TokenVerifier
from fastmcp.server.dependencies import get_access_token

from notes_ai.core.db import get_engine
from notes_ai.core.errors import ErrorCode, NotesAIError
from notes_ai.policy.clients import Client, client_by_token, load_client


class NotesTokenVerifier(TokenVerifier):
    async def verify_token(self, token: str) -> AccessToken | None:
        async with get_engine().connect() as conn:
            client = await client_by_token(conn, token)
        if client is None:
            return None
        return AccessToken(token=token, client_id=str(client.id), scopes=list(client.scopes))


async def current_client() -> Client:
    """The client whose token authenticated this MCP request."""
    token = get_access_token()
    if token is None:
        raise NotesAIError(ErrorCode.FORBIDDEN, "a bearer token is required")
    async with get_engine().connect() as conn:
        client = await load_client(conn, UUID(token.client_id))
    if client is None:
        raise NotesAIError(ErrorCode.FORBIDDEN, "this token was revoked")
    return client
