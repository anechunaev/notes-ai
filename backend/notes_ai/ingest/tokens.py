"""Token counting with the embedding model's tokenizer (§2.4), not character counts."""

import threading
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path

from notes_ai.obs.logging import get_logger

log = get_logger(__name__)
_lock = threading.Lock()

Counter = Callable[[str], int]


def _estimate(text: str) -> int:
    # XLM-R averages roughly 3-4 characters per token on mixed-language prose; err high.
    return max(1, len(text) // 3)


@lru_cache(maxsize=4)
def get_counter(spec: str) -> Counter:
    """`spec` is a tokenizer.json path or a Hugging Face repo id. Falls back to an estimate."""
    with _lock:
        try:
            from tokenizers import Tokenizer

            path = Path(spec)
            tok = (
                Tokenizer.from_file(str(path))
                if path.is_file()
                else Tokenizer.from_pretrained(spec)
            )
        except Exception as exc:
            log.warning("ingest.tokenizer_unavailable", tokenizer=spec, error=str(exc)[:200])
            return _estimate
    return lambda text: len(tok.encode(text, add_special_tokens=False).ids)
