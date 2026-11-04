"""Chat model construction from config (§2.7).

`chat` streams answers; `router` is constrained to the route JSON schema; `utility` serves short
plain-text calls (query rewrite and session summaries). `fallback` (`fallback_chat_model`) takes
over an answer when `chat` stays unreachable after its retries (§4.1). `build_summary_model`
serves ingest's folder summaries. Only the Ollama provider is wired up: other providers plug in
here without touching the graph.
"""

import re
from dataclasses import dataclass
from typing import Literal

from langchain_core.language_models import BaseChatModel
from pydantic import BaseModel

from notes_ai.core.config import Settings


class RouteDecision(BaseModel):
    route: Literal["chat", "retrieve", "act"]


class FolderSummary(BaseModel):
    kind: Literal["project", "collection"]
    summary: str


def json_object(content: str) -> str:
    """The JSON object in a structured-output reply (some models wrap it in prose)."""
    match = re.search(r"\{.*\}", content, flags=re.DOTALL)
    if match is None:
        raise ValueError("no JSON object in the reply")
    return match.group(0)


@dataclass(frozen=True)
class Models:
    chat: BaseChatModel
    router: BaseChatModel
    utility: BaseChatModel
    chat_name: str
    # `provider:model` of the router/utility model (priced per step); defaults to `chat_name`.
    router_name: str | None = None
    fallback: BaseChatModel | None = None
    fallback_name: str | None = None

    @property
    def router_label(self) -> str:
        return self.router_name or self.chat_name


def _ollama(settings: Settings, model: str, **kwargs) -> BaseChatModel:
    if settings.llm_provider != "ollama":
        raise ValueError(f"llm_provider {settings.llm_provider!r} is not supported yet")
    from langchain_ollama import ChatOllama

    return ChatOllama(
        model=model,
        base_url=settings.llm_base_url,
        num_ctx=settings.num_ctx,
        keep_alive=settings.keep_alive,
        # The httpx client's own bound; the graph enforces first-token and total deadlines.
        client_kwargs={"timeout": settings.llm_timeout.total_seconds()},
        **kwargs,
    )


def build_summary_model(settings: Settings) -> BaseChatModel:
    """`summary_model`, constrained to the folder summary JSON schema."""
    return _ollama(
        settings,
        settings.summary_model or settings.chat_model,
        temperature=0,
        reasoning="low",
        format=FolderSummary.model_json_schema(),
    )


def build_models(settings: Settings) -> Models:
    def ollama(model: str, **kwargs) -> BaseChatModel:
        return _ollama(settings, model, **kwargs)

    router_model = settings.router_model or settings.chat_model
    fallback = settings.fallback_chat_model
    return Models(
        # Reasoning output is kept out of `content` (it lands in additional_kwargs).
        chat=ollama(settings.chat_model, temperature=settings.chat_temperature, reasoning=True),
        router=ollama(
            router_model,
            temperature=0,
            reasoning="low",
            format=RouteDecision.model_json_schema(),
        ),
        utility=ollama(router_model, temperature=0, reasoning="low"),
        chat_name=f"{settings.llm_provider}:{settings.chat_model}",
        router_name=f"{settings.llm_provider}:{router_model}",
        fallback=(
            ollama(fallback, temperature=settings.chat_temperature, reasoning=True)
            if fallback
            else None
        ),
        fallback_name=f"{settings.llm_provider}:{fallback}" if fallback else None,
    )


class JudgeModel:
    """`judge_model` for evals (§3.2): a JSON-constrained call per judge, temperature 0."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self.name = f"{settings.llm_provider}:{settings.judge_model or settings.chat_model}"

    def bind(self, schema: type[BaseModel]) -> BaseChatModel:
        return _ollama(
            self.settings,
            self.settings.judge_model or self.settings.chat_model,
            temperature=0,
            reasoning="low",
            format=schema.model_json_schema(),
        )
