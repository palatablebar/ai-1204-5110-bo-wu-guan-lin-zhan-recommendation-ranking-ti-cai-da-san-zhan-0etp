"""Service facade for M7 visit_rank_recorder."""

from __future__ import annotations

from pathlib import Path
from typing import Sequence

from exhibit_feed_rank.closing_decay_boost.contracts import ClosingScheduleResult
from exhibit_feed_rank.core.gallery_wal_db import GalleryWalStore
from exhibit_feed_rank.curator_quota_book.contracts import (
    GalleryQuotaPolicy,
    ThemeSlotAllocation,
)

from .contracts import ReconciliationReport, RecordedScheduleLedger
from .recorder import VisitRankReconciler, build_hall_distribution


class VisitRankRecorderService:
    """Public service facade for persisting reconciled exhibition schedules and atomic exports."""

    def __init__(self, store: GalleryWalStore) -> None:
        self._reconciler = VisitRankReconciler(store=store)

    @staticmethod
    def build_hall_distribution(
        schedule_result: ClosingScheduleResult,
        policy: GalleryQuotaPolicy,
    ) -> dict:
        """Public hall-distribution aggregation shared by the ranking entry and ledger."""
        return build_hall_distribution(schedule_result, policy)

    def record_and_reconcile(
        self,
        visitor_id: str,
        schedule_result: ClosingScheduleResult,
        policy: GalleryQuotaPolicy,
        slot_allocation: ThemeSlotAllocation,
        export_path: str | Path | None = None,
        batch_id: str | None = None,
        hall_yield_demoted_ids: Sequence[str] = (),
        hall_waitlist_yielded_ids: Sequence[str] = (),
    ) -> RecordedScheduleLedger:
        return self._reconciler.record(
            visitor_id=visitor_id,
            schedule=schedule_result,
            policy=policy,
            slot_allocation=slot_allocation,
            export_path=export_path,
            batch_id=batch_id,
            hall_yield_demoted_ids=hall_yield_demoted_ids,
            hall_waitlist_yielded_ids=hall_waitlist_yielded_ids,
        )

    def preview_reconciliation(
        self,
        batch_id: str,
        visitor_id: str,
        schedule_result: ClosingScheduleResult,
        policy: GalleryQuotaPolicy,
        slot_allocation: ThemeSlotAllocation,
        hall_yield_demoted_ids: Sequence[str] = (),
        hall_waitlist_yielded_ids: Sequence[str] = (),
    ) -> ReconciliationReport:
        return self._reconciler.reconcile(
            batch_id=batch_id,
            visitor_id=visitor_id,
            schedule=schedule_result,
            policy=policy,
            slot_allocation=slot_allocation,
            hall_yield_demoted_ids=hall_yield_demoted_ids,
            hall_waitlist_yielded_ids=hall_waitlist_yielded_ids,
        )

    def fetch_ledger(self, batch_id: str) -> RecordedScheduleLedger | None:
        return self._reconciler.get_ledger(batch_id)

    def list_recent_ledgers(self, limit: int = 20) -> list[RecordedScheduleLedger]:
        return self._reconciler.list_recent(limit=limit)
