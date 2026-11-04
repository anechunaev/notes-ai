"""Client and token admin (§2.12): list, create (the token is returned once), update, revoke.
Needs the `admin` scope. Every change is audited."""

from typing import Literal
from uuid import UUID

from fastapi import APIRouter
from pydantic import BaseModel, Field

from notes_ai.api.auth import Owner
from notes_ai.core.db import get_engine
from notes_ai.policy import clients

router = APIRouter(tags=["clients"])

Scope = Literal["read", "create", "modify", "delete", "approve", "sessions", "admin"]


class ClientCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    scopes: list[Scope] = Field(default_factory=lambda: ["read", "sessions"])
    path_allow: list[str] = Field(default_factory=lambda: ["**"], max_length=50)
    path_deny: list[str] = Field(default_factory=list, max_length=50)
    policy_overrides: dict[Literal["create", "modify"], Literal["auto", "approve"]] = Field(
        default_factory=dict
    )


class ClientPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    scopes: list[Scope] | None = None
    path_allow: list[str] | None = Field(default=None, max_length=50)
    path_deny: list[str] | None = Field(default=None, max_length=50)
    policy_overrides: dict[Literal["create", "modify"], Literal["auto", "approve"]] | None = None


@router.get("/clients")
async def list_clients(principal: Owner):
    principal.client.require("admin")
    async with get_engine().connect() as conn:
        return {"clients": await clients.list_clients(conn)}


@router.post("/clients", status_code=201)
async def create_client(body: ClientCreate, principal: Owner):
    principal.client.require("admin")
    async with get_engine().begin() as conn:
        client, token = await clients.create_client(
            conn,
            name=body.name,
            scopes=list(body.scopes),
            path_allow=body.path_allow,
            path_deny=body.path_deny,
            policy_overrides=dict(body.policy_overrides),
            actor=principal.client.id,
        )
    return {"client": client, "token": token}


@router.patch("/clients/{client_id}")
async def update_client(client_id: UUID, body: ClientPatch, principal: Owner):
    principal.client.require("admin")
    async with get_engine().begin() as conn:
        client = await clients.update_client(
            conn,
            client_id,
            actor=principal.client.id,
            name=body.name,
            scopes=list(body.scopes) if body.scopes is not None else None,
            path_allow=body.path_allow,
            path_deny=body.path_deny,
            policy_overrides=(
                dict(body.policy_overrides) if body.policy_overrides is not None else None
            ),
        )
    return {"client": client}


@router.delete("/clients/{client_id}")
async def revoke_client(client_id: UUID, principal: Owner):
    principal.client.require("admin")
    async with get_engine().begin() as conn:
        client = await clients.revoke_client(conn, client_id, actor=principal.client.id)
    return {"client": client}
