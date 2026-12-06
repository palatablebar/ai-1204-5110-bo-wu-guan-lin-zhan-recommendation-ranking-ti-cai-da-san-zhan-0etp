"""M5 closing_decay_boost: closing countdown half-life boost and new-exhibition protection."""

from .contracts import (
    ClosingScheduleResult,
    DecayCurveConfig,
    ScheduleRankedExhibit,
)
from .hall_layout import (
    adjacent_hall_pairs,
    count_adjacent_hall_violations,
    hall_counts,
    hall_multiset_feasible,
)
from .service import ClosingDecayBoostService

__all__ = [
    "ClosingDecayBoostService",
    "ClosingScheduleResult",
    "DecayCurveConfig",
    "ScheduleRankedExhibit",
    "adjacent_hall_pairs",
    "count_adjacent_hall_violations",
    "hall_counts",
    "hall_multiset_feasible",
]
