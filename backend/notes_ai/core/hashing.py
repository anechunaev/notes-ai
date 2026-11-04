import hashlib
import json
from typing import Any


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return sha256_bytes(text.encode("utf-8"))


def canonical_json(value: Any) -> str:
    """Stable JSON encoding: sorted keys, no whitespace, UTF-8 kept as-is."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def args_hash(tool: str, args: dict[str, Any]) -> str:
    """sha256(canonical_json(tool, args)), which binds an approval to exact arguments."""
    return sha256_text(canonical_json({"tool": tool, "args": args}))
