"""Reciprocal rank fusion and per-note diversity (§2.4)."""

from collections.abc import Callable, Hashable, Iterable, Sequence


def rrf[K: Hashable](
    rankings: dict[str, Sequence[K]], weights: dict[str, float] | None = None, k: int = 60
) -> list[tuple[K, float]]:
    """`score = Σ w_b / (k + rank_b)` with 1-based ranks. Single-branch hits are kept.

    Ties are broken by the item key (chunk ids), so the order is deterministic.
    """
    weights = weights or {}
    scores: dict[K, float] = {}
    for branch, ranked in rankings.items():
        w = weights.get(branch, 1.0)
        for rank, item in enumerate(ranked, start=1):
            scores[item] = scores.get(item, 0.0) + w / (k + rank)
    return sorted(scores.items(), key=lambda kv: (-kv[1], str(kv[0])))


def cap_per_group[T](items: Iterable[T], key: Callable[[T], Hashable], cap: int) -> list[T]:
    """Keep at most `cap` items per group, preserving order."""
    counts: dict[Hashable, int] = {}
    out: list[T] = []
    for item in items:
        g = key(item)
        if counts.get(g, 0) < cap:
            counts[g] = counts.get(g, 0) + 1
            out.append(item)
    return out
