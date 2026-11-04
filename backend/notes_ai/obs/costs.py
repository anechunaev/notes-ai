"""Cost table (§3.1): USD per 1M tokens from `config/prices.yaml`, keyed `provider:model`.

Local models cost $0 and are tracked by GPU-seconds instead. A missing file or an unknown model
also costs $0 (logged once per model), so pricing can never break a run.
"""

from decimal import Decimal
from functools import lru_cache
from pathlib import Path

import yaml

from notes_ai.core.config import prices_file
from notes_ai.obs.logging import get_logger

log = get_logger(__name__)

PER = Decimal(1_000_000)


@lru_cache
def load_prices(path: Path | None = None) -> dict[str, tuple[Decimal, Decimal]]:
    path = path or prices_file()
    try:
        raw = yaml.safe_load(path.read_text()) or {}
    except FileNotFoundError:
        log.warning("prices.missing", path=str(path))
        return {}
    return {
        name: (Decimal(str(p.get("input", 0))), Decimal(str(p.get("output", 0))))
        for name, p in (raw.get("models") or {}).items()
    }


_warned: set[str] = set()


def cost(
    model: str | None,
    tokens_in: int | None,
    tokens_out: int | None,
    prices: dict[str, tuple[Decimal, Decimal]] | None = None,
) -> Decimal:
    if not model or not (tokens_in or tokens_out):
        return Decimal(0)
    table = load_prices() if prices is None else prices
    price = table.get(model)
    if price is None:
        if model not in _warned:
            _warned.add(model)
            log.warning("prices.unknown_model", model=model)
        return Decimal(0)
    return (price[0] * (tokens_in or 0) + price[1] * (tokens_out or 0)) / PER
