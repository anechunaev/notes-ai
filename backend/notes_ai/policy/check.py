"""Permission check and approval policy (§1.4, §2.10), run before every tool call.

`tool.tier ∈ client.scopes` AND every path is in the client's scope and not globally excluded →
then the approval policy (tier default, per-client override) decides `auto | approve`.
`destructive` always needs approval: no setting or override can relax it.
"""

from dataclasses import dataclass
from typing import Literal

from notes_ai.core.config import Settings
from notes_ai.policy.clients import Client
from notes_ai.vault import guard

Tier = Literal["read", "create", "modify", "destructive"]
Outcome = Literal["auto", "approve", "deny"]

TIER_SCOPE: dict[str, str] = {
    "read": "read",
    "create": "create",
    "modify": "modify",
    "destructive": "delete",
}


@dataclass(frozen=True)
class Decision:
    outcome: Outcome
    reason: str = ""

    def to_dict(self) -> dict[str, str]:
        return {"policy": self.outcome, "reason": self.reason}


def default_policy(tier: str, settings: Settings) -> Outcome:
    if tier == "read":
        return "auto"
    if tier == "create":
        return settings.approval_create
    if tier == "modify":
        return settings.approval_modify
    return "approve"


def decide(client: Client, tier: str, paths: list[str], settings: Settings) -> Decision:
    scope_name = TIER_SCOPE.get(tier)
    if scope_name is None:
        return Decision("deny", f"unknown tier {tier!r}")
    if scope_name not in client.scopes:
        return Decision("deny", f"client lacks scope: {scope_name}")
    scope = client.scope
    for path in paths:
        if reason := guard.ignored_reason(path, settings.exclude_globs):
            return Decision("deny", f"{path}: {reason}")
        if not scope.allows(path):
            return Decision("deny", f"{path}: outside the client's scope")
    if tier == "destructive":
        return Decision("approve", "destructive actions always need approval")
    if tier == "read":
        return Decision("auto")
    override = client.policy_overrides.get(tier)
    if override in ("auto", "approve"):
        return Decision(override, "client override")
    return Decision(default_policy(tier, settings), "default")
