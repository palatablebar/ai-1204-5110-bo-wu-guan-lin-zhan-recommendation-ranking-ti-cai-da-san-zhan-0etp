"""Pure hall-adjacency layout helpers for the final schedule de-stacking constraint.

The business rule is strict: *multiple temporary exhibitions in the same hall must not be
stacked in two adjacent positions* (``hall_id[i] != hall_id[i+1]`` for every adjacent pair).

These helpers are deliberately dependency-free so M5 ordering, M7 reconciliation and the
orchestration layer can share one deterministic definition of the constraint.
"""

from __future__ import annotations

from collections import Counter
from typing import Sequence


def count_adjacent_hall_violations(halls: Sequence[str]) -> int:
    """Count adjacent position pairs that share the same hall (single-hall consecutive stacks)."""
    return sum(1 for prev, curr in zip(halls, halls[1:]) if prev == curr)


def hall_counts(halls: Sequence[str]) -> dict[str, int]:
    """Deterministic per-hall exhibition counts preserving first-seen order."""
    counts: dict[str, int] = {}
    for hall in halls:
        counts[str(hall)] = counts.get(str(hall), 0) + 1
    return counts


def hall_multiset_feasible(halls: Sequence[str]) -> bool:
    """Whether a permutation with no equal adjacent hall exists for this hall multiset.

    Necessary and sufficient rearrangement condition: the most frequent hall may occupy at
    most ``ceil(n / 2)`` slots (it needs a different-hall separator between every pair).
    When the condition fails the adjacency rule is mathematically impossible (e.g. four
    exhibits all belonging to one hall), so callers degrade safely instead of crashing.
    """
    if len(halls) <= 1:
        return True
    counts = Counter(str(h) for h in halls)
    return max(counts.values()) <= (len(halls) + 1) // 2


def adjacent_hall_pairs(halls: Sequence[str]) -> list[tuple[int, int, str]]:
    """Return the concrete violating adjacent pairs as ``(position_i, position_{i+1}, hall)``."""
    return [
        (idx, idx + 1, str(prev))
        for idx, (prev, curr) in enumerate(zip(halls, halls[1:]))
        if prev == curr
    ]
