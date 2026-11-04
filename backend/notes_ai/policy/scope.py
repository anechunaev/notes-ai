"""Folder scopes as path globs, evaluated identically in Python and in Postgres (§2.10).

Globs are vault-relative POSIX paths: `**` matches any number of path segments (including none),
`*` matches within one segment, `?` matches one character. A glob is translated into a regex
that only uses constructs shared by Python `re` and Postgres AREs, so `Scope.allows` and the SQL
filter used inside both retrieval branches agree exactly.
"""

import re
from dataclasses import dataclass, field
from functools import lru_cache


def _literal(ch: str) -> str:
    # Backslash + non-alphanumeric is that literal character in both Python and Postgres AREs.
    # Alphanumerics (any script) must stay bare: `\d`, `\w`, ... are escapes in both.
    if ch.isalnum() or ch in "_/ -":
        return ch
    return "\\" + ch


@lru_cache(maxsize=1024)
def glob_to_regex(glob: str) -> str:
    glob = glob.strip().lstrip("/")
    out: list[str] = []
    i = 0
    while i < len(glob):
        ch = glob[i]
        if glob.startswith("**", i):
            i += 2
            if i < len(glob) and glob[i] == "/":
                # `**/` matches zero or more whole segments.
                out.append("(.*/)?")
                i += 1
            else:
                out.append(".*")
            continue
        if ch == "*":
            out.append("[^/]*")
        elif ch == "?":
            out.append("[^/]")
        else:
            out.append(_literal(ch))
        i += 1
    # A glob naming a folder also covers everything under it (`Private` == `Private/**`).
    return "^" + "".join(out) + "(/.*)?$"


def matches_any(path: str, globs: list[str] | tuple[str, ...]) -> bool:
    return any(re.match(glob_to_regex(g), path) for g in globs)


@dataclass(frozen=True)
class Scope:
    """Which vault paths a client may see. Deny wins over allow."""

    path_allow: tuple[str, ...] = ("**",)
    path_deny: tuple[str, ...] = field(default_factory=tuple)

    @classmethod
    def owner(cls) -> "Scope":
        return cls()

    def with_excludes(self, exclude_globs: list[str]) -> "Scope":
        """The effective scope: globally excluded paths are denied for every client."""
        return Scope(self.path_allow, (*self.path_deny, *exclude_globs))

    def allows(self, path: str) -> bool:
        return matches_any(path, self.path_allow) and not matches_any(path, self.path_deny)

    def sql_params(self) -> dict[str, list[str]]:
        """Bind params for `path ~ ANY(:scope_allow) AND NOT path ~ ANY(:scope_deny)`."""
        return {
            "scope_allow": [glob_to_regex(g) for g in self.path_allow],
            "scope_deny": [glob_to_regex(g) for g in self.path_deny],
        }


SCOPE_SQL = "(n.path ~ ANY(:scope_allow) AND NOT n.path ~ ANY(:scope_deny))"
