"""Closing countdown half-life weighting and new-exhibition cold-start protection engine for M5."""

from __future__ import annotations

import math
from typing import Sequence

from exhibit_feed_rank.theme_window_mixer.contracts import (
    MixedExhibitItem,
    ThemeMixReport,
)

from .contracts import (
    ClosingScheduleResult,
    DecayCurveConfig,
    ScheduleRankedExhibit,
)
from .hall_layout import (
    count_adjacent_hall_violations,
    hall_counts,
    hall_multiset_feasible,
)


def compute_closing_urgency_boost(days_to_close: float, config: DecayCurveConfig) -> float:
    """Exponential half-life boost favoring exhibitions nearing closure without exploding near 0."""
    if not math.isfinite(days_to_close) or days_to_close <= 0.0:
        return 0.0
    half_life = max(0.5, float(config.closing_half_life_days))
    max_boost = max(0.0, float(config.closing_max_boost))
    if days_to_close <= config.urgent_horizon_days:
        elapsed = max(0.0, days_to_close - 1.0)
        raw = max_boost * (0.5 ** (elapsed / half_life))
        return max(0.0, min(max_boost, raw))
    # Smooth tail beyond urgent horizon so boundary at urgent_horizon_days is continuous
    boundary_val = max_boost * (0.5 ** (max(0.0, config.urgent_horizon_days - 1.0) / half_life))
    tail_days = days_to_close - config.urgent_horizon_days
    tail = boundary_val * math.exp(-tail_days / (half_life * 2.0))
    return max(0.0, tail)


def compute_cold_start_boost(
    days_since_open: float,
    daily_impressions: int,
    config: DecayCurveConfig,
) -> tuple[float, bool]:
    """Compute exposure-floor boost for newly opened exhibitions under daily impression floor."""
    if not math.isfinite(days_since_open) or days_since_open < 0.0:
        return 0.0, False
    if days_since_open > config.cold_start_window_days:
        return 0.0, False
    floor = max(1, int(config.cold_start_impression_floor))
    if daily_impressions >= floor:
        return 0.0, False
    deficit_ratio = max(0.0, min(1.0, 1.0 - (max(0, daily_impressions) / float(floor))))
    age_factor = max(0.0, min(1.0, 1.0 - (days_since_open / (config.cold_start_window_days + 1.0))))
    boost = config.cold_start_max_boost * deficit_ratio * (0.4 + 0.6 * age_factor)
    return max(0.0, min(config.cold_start_max_boost, boost)), True


def _window_theme_count(themes: Sequence[str], theme: str, window_size: int) -> int:
    if window_size <= 1 or not themes:
        return 0
    return sum(1 for t in themes[-(window_size - 1) :] if t == theme)


def _check_window_preserved(
    themes: Sequence[str],
    window_size: int,
    max_per_theme: int,
) -> bool:
    if window_size <= 1 or len(themes) <= 1:
        return True
    for start in range(len(themes)):
        end = min(len(themes), start + window_size)
        counts: dict[str, int] = {}
        for t in themes[start:end]:
            counts[t] = counts.get(t, 0) + 1
            if counts[t] > max_per_theme:
                return False
    return True


def _count_theme_window_violations(
    themes: Sequence[str],
    window_size: int,
    max_per_theme: int,
) -> int:
    if window_size <= 1 or len(themes) <= 1:
        return 0
    violations = 0
    for start in range(len(themes)):
        end = min(len(themes), start + window_size)
        counts: dict[str, int] = {}
        for t in themes[start:end]:
            counts[t] = counts.get(t, 0) + 1
        if any(c > max_per_theme for c in counts.values()):
            violations += 1
    return violations


def _candidate_violation_counts(
    seq: Sequence[ScheduleRankedExhibit],
    window_size: int,
    max_per_theme: int,
) -> tuple[int, int]:
    halls = [item.hall_id for item in seq]
    themes = [item.theme for item in seq]
    return (
        count_adjacent_hall_violations(halls),
        _count_theme_window_violations(themes, window_size, max_per_theme),
    )


def _repair_hall_adjacency(
    ordered: list[ScheduleRankedExhibit],
    window_size: int,
    max_per_theme: int,
) -> list[ScheduleRankedExhibit]:
    """Deterministic local-move repair eliminating adjacent same-hall stacks.

    Starts from the theme-window-optimal greedy order and applies the first deterministic
    swap/insertion move that strictly reduces hall conflicts while never increasing
    theme-window violations. Only runs for hall multisets that admit a no-adjacent
    arrangement; for structurally impossible multisets (e.g. every exhibit in one hall) the
    score/theme-optimal order is left untouched and the unavoidable pairs are counted.
    """
    halls = [item.hall_id for item in ordered]
    if not hall_multiset_feasible(halls):
        return ordered

    current_hall_violations, baseline_theme_violations = _candidate_violation_counts(
        ordered, window_size, max_per_theme
    )
    if current_hall_violations == 0:
        return ordered

    seq = list(ordered)
    max_moves = max(1, len(seq) * len(seq) + 4)

    for _ in range(max_moves):
        conflict_idx = next(
            (i for i in range(len(seq) - 1) if seq[i].hall_id == seq[i + 1].hall_id),
            None,
        )
        if conflict_idx is None:
            break

        candidates: list[list[ScheduleRankedExhibit]] = []

        # Move 1/2: swap either item of the conflicting pair with any later position.
        for anchor in (conflict_idx + 1, conflict_idx):
            for j in range(conflict_idx + 2, len(seq)):
                swapped = list(seq)
                swapped[anchor], swapped[j] = swapped[j], swapped[anchor]
                candidates.append(swapped)

        # Move 3: relocate either item of the conflicting pair to every other gap.
        for anchor in (conflict_idx + 1, conflict_idx):
            item = seq[anchor]
            without = [x for idx, x in enumerate(seq) if idx != anchor]
            for gap in range(len(without) + 1):
                if gap == anchor:
                    continue  # same gap as original
                inserted = list(without)
                inserted.insert(gap, item)
                candidates.append(inserted)

        accepted = None
        for candidate in candidates:
            hall_violations, theme_violations = _candidate_violation_counts(
                candidate, window_size, max_per_theme
            )
            if (
                hall_violations < current_hall_violations
                and theme_violations <= baseline_theme_violations
            ):
                accepted = candidate
                current_hall_violations = hall_violations
                break

        if accepted is None:
            break
        seq = accepted
    return seq


def _search_joint_constraint_order(
    scored_pool: Sequence[ScheduleRankedExhibit],
    window_size: int,
    max_per_theme: int,
    node_budget: int = 200_000,
) -> list[ScheduleRankedExhibit] | None:
    """Bounded deterministic DFS for an ordering satisfying BOTH constraints.

    Candidates are tried in the same score-faithful order as the greedy sort, so the first
    complete solution is the lexicographically highest-score feasible permutation (with
    backtracking). Returns None when the search budget is exhausted or no joint feasible
    ordering exists (the caller keeps the best-effort repaired order).
    """
    ordered_pool = sorted(
        scored_pool,
        key=lambda it: (-it.final_schedule_score, it.days_to_close, it.exhibit_id),
    )
    n = len(ordered_pool)
    if n == 0:
        return []

    budget = {"nodes": 0}
    dead_states: set[tuple] = set()
    solution: list[int] = []

    def recent_theme_count(recent: Sequence[str], theme: str) -> int:
        return sum(1 for t in recent if t == theme)

    def dfs(remaining: tuple[int, ...], last_hall: str | None, recent_themes: tuple[str, ...]) -> bool:
        budget["nodes"] += 1
        if budget["nodes"] > node_budget:
            return False
        if not remaining:
            return True
        state = (remaining, last_hall, recent_themes)
        if state in dead_states:
            return False

        for idx in remaining:
            item = ordered_pool[idx]
            if window_size > 1 and recent_theme_count(recent_themes, item.theme) >= max_per_theme:
                continue
            if last_hall is not None and item.hall_id == last_hall:
                continue
            new_recent = recent_themes + (item.theme,)
            if window_size > 1:
                new_recent = new_recent[-(window_size - 1) :]
            else:
                new_recent = ()
            next_remaining = tuple(x for x in remaining if x != idx)
            solution.append(idx)
            if dfs(next_remaining, item.hall_id, new_recent):
                return True
            solution.pop()

        dead_states.add(state)
        return False

    if dfs(tuple(range(n)), None, ()):
        return [ordered_pool[idx] for idx in solution]
    return None


class ClosingDecayBoostEngine:
    """Applies temporal urgency and cold-start floor curves while maintaining theme window constraints."""

    def __init__(self, config: DecayCurveConfig | None = None) -> None:
        self.config = config or DecayCurveConfig()

    def _score_candidate(self, mixed: MixedExhibitItem) -> ScheduleRankedExhibit:
        cand = mixed.arbitrated.scored.candidate
        title = cand.title if cand is not None else mixed.exhibit_id
        days_to_close = cand.days_to_close if cand is not None else 30.0
        days_since_open = cand.days_since_open if cand is not None else 15.0
        daily_impressions = cand.daily_impressions if cand is not None else 2000

        closing_boost = compute_closing_urgency_boost(days_to_close, self.config)
        cold_boost, is_cold_protected = compute_cold_start_boost(
            days_since_open=days_since_open,
            daily_impressions=daily_impressions,
            config=self.config,
        )
        is_closing_soon = 0.0 < days_to_close <= self.config.urgent_horizon_days
        final_score = mixed.blended_score + closing_boost + cold_boost

        return ScheduleRankedExhibit(
            rank_position=0,
            exhibit_id=mixed.exhibit_id,
            title=title,
            theme=mixed.theme,
            hall_id=mixed.hall_id,
            recall_channel=mixed.recall_channel,
            base_mixed_score=mixed.blended_score,
            closing_boost=closing_boost,
            cold_start_boost=cold_boost,
            final_schedule_score=final_score,
            days_to_close=days_to_close,
            days_since_open=days_since_open,
            daily_impressions=daily_impressions,
            is_closing_soon=is_closing_soon,
            is_cold_start_protected=is_cold_protected,
            policy_version=mixed.policy_version,
            mixed_item=mixed,
        )

    def _theme_window_greedy(
        self,
        scored_pool: list[ScheduleRankedExhibit],
        window_size: int,
        max_per_theme: int,
    ) -> list[ScheduleRankedExhibit]:
        """Legacy score-faithful greedy ordering enforcing the sliding theme window."""
        remaining = sorted(
            scored_pool,
            key=lambda it: (-it.final_schedule_score, it.days_to_close, it.exhibit_id),
        )
        ordered: list[ScheduleRankedExhibit] = []
        themes: list[str] = []

        while remaining:
            pick_idx: int | None = None
            for idx, item in enumerate(remaining):
                if _window_theme_count(themes, item.theme, window_size) < max_per_theme:
                    pick_idx = idx
                    break
            if pick_idx is None:
                pick_idx = 0
            chosen = remaining.pop(pick_idx)
            ordered.append(chosen)
            themes.append(chosen.theme)
        return ordered

    def _window_aware_reorder(
        self,
        scored_pool: list[ScheduleRankedExhibit],
        window_size: int,
        max_per_theme: int,
        hall_adjacency_required: bool = True,
    ) -> list[ScheduleRankedExhibit]:
        """Final ordering preserving the theme window and de-stacking adjacent same halls.

        The theme-window greedy stays the primary score-faithful order (preserving the
        established sliding-window invariant and all prior ordering semantics); a bounded
        deterministic local-move repair then removes adjacent same-hall stacks whenever a
        theme-preserving move exists. If the local repair stalls on an adversarial layout, a
        bounded joint-constraint DFS finds a feasible permutation. Structurally infeasible
        hall multisets are returned unchanged and their unavoidable pairs are counted by the
        caller/reconciler.
        """
        ordered = self._theme_window_greedy(scored_pool, window_size, max_per_theme)
        if not hall_adjacency_required:
            return ordered

        halls = [item.hall_id for item in ordered]
        if not hall_multiset_feasible(halls):
            return ordered

        repaired = _repair_hall_adjacency(ordered, window_size, max_per_theme)
        if count_adjacent_hall_violations([item.hall_id for item in repaired]) == 0:
            return repaired

        joint_order = _search_joint_constraint_order(
            scored_pool, window_size=window_size, max_per_theme=max_per_theme
        )
        if joint_order is not None:
            joint_hall_violations = count_adjacent_hall_violations(
                [item.hall_id for item in joint_order]
            )
            joint_theme_violations = _count_theme_window_violations(
                [item.theme for item in joint_order], window_size, max_per_theme
            )
            if joint_hall_violations == 0 and joint_theme_violations == 0:
                return joint_order
        return repaired

    def apply(
        self,
        mix_report: ThemeMixReport,
        hall_adjacency_required: bool = True,
    ) -> ClosingScheduleResult:
        if not mix_report.items:
            return ClosingScheduleResult(
                policy_version=mix_report.policy_version,
                ranked_items=(),
                closing_soon_count=0,
                cold_start_protected_count=0,
                window_preserved=True,
                window_size=mix_report.window_size,
                max_per_theme_in_window=mix_report.max_per_theme_in_window,
                total_slots=mix_report.total_slots,
                cold_start_promoted_ids=(),
                hall_adjacency_required=hall_adjacency_required,
                hall_adjacency_violations=0,
                hall_adjacency_preserved=True,
                hall_distribution={},
            )

        selected_scored = [self._score_candidate(item) for item in mix_report.items]
        overflow_scored = [self._score_candidate(item) for item in mix_report.overflow_items]

        # Cold-start exposure floor preservation: if selected slate has fewer cold-start exhibits
        # than min_cold_start_slots and overflow contains eligible cold-start items, promote them.
        promoted_ids: list[str] = []
        current_cold = sum(1 for it in selected_scored if it.is_cold_start_protected)
        needed_cold = max(0, self.config.min_cold_start_slots - current_cold)

        if needed_cold > 0 and overflow_scored:
            overflow_cold = sorted(
                [it for it in overflow_scored if it.is_cold_start_protected],
                key=lambda it: (-it.final_schedule_score, it.daily_impressions, it.exhibit_id),
            )
            replaceable = sorted(
                [it for it in selected_scored if not it.is_cold_start_protected and not it.is_closing_soon],
                key=lambda it: (it.final_schedule_score, it.exhibit_id),
            )
            if not replaceable:
                replaceable = sorted(
                    [it for it in selected_scored if not it.is_cold_start_protected],
                    key=lambda it: (it.final_schedule_score, it.exhibit_id),
                )
            for cold_item, drop_item in zip(overflow_cold[:needed_cold], replaceable[:needed_cold]):
                selected_scored = [it for it in selected_scored if it.exhibit_id != drop_item.exhibit_id]
                selected_scored.append(cold_item)
                promoted_ids.append(cold_item.exhibit_id)

        reordered = self._window_aware_reorder(
            selected_scored,
            window_size=mix_report.window_size,
            max_per_theme=mix_report.max_per_theme_in_window,
            hall_adjacency_required=hall_adjacency_required,
        )

        final_items: list[ScheduleRankedExhibit] = []
        for pos, item in enumerate(reordered, start=1):
            final_items.append(
                ScheduleRankedExhibit(
                    rank_position=pos,
                    exhibit_id=item.exhibit_id,
                    title=item.title,
                    theme=item.theme,
                    hall_id=item.hall_id,
                    recall_channel=item.recall_channel,
                    base_mixed_score=item.base_mixed_score,
                    closing_boost=item.closing_boost,
                    cold_start_boost=item.cold_start_boost,
                    final_schedule_score=item.final_schedule_score,
                    days_to_close=item.days_to_close,
                    days_since_open=item.days_since_open,
                    daily_impressions=item.daily_impressions,
                    is_closing_soon=item.is_closing_soon,
                    is_cold_start_protected=item.is_cold_start_protected,
                    policy_version=item.policy_version,
                    mixed_item=item.mixed_item,
                )
            )

        themes_final = [it.theme for it in final_items]
        window_ok = _check_window_preserved(
            themes_final,
            window_size=mix_report.window_size,
            max_per_theme=mix_report.max_per_theme_in_window,
        )
        halls_final = [it.hall_id for it in final_items]
        hall_violations = count_adjacent_hall_violations(halls_final) if hall_adjacency_required else 0
        hall_preserved = hall_violations == 0
        return ClosingScheduleResult(
            policy_version=mix_report.policy_version,
            ranked_items=tuple(final_items),
            closing_soon_count=sum(1 for it in final_items if it.is_closing_soon),
            cold_start_protected_count=sum(1 for it in final_items if it.is_cold_start_protected),
            window_preserved=window_ok,
            window_size=mix_report.window_size,
            max_per_theme_in_window=mix_report.max_per_theme_in_window,
            total_slots=mix_report.total_slots,
            cold_start_promoted_ids=tuple(promoted_ids),
            hall_adjacency_required=hall_adjacency_required,
            hall_adjacency_violations=hall_violations,
            hall_adjacency_preserved=hall_preserved,
            hall_distribution=hall_counts(halls_final),
        )
