"""Regression tests for hall de-stacking, the 90% crowd-yield rule, version convergence,
and the hall distribution written into the M7 reconciliation ledger.

These tests encode the continuation requirements:
  * same-hall exhibitions must never occupy two adjacent final positions;
  * at >= 90% of the effective hall cap, same-hall waitlist candidates are demoted/yield;
  * lowering hall caps in the M6 WAL ledger and bumping the version makes the next
    ranking pass converge immediately;
  * the final hall distribution is persisted in the reconciliation ledger and delivered
    through the existing /api/rerank and /api/quota entry points.
"""

from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path

from exhibit_feed_rank.booking_ctr_scorer import BookingCtrScorerService
from exhibit_feed_rank.booking_ctr_scorer.contracts import ScoredExhibit
from exhibit_feed_rank.cli import (
    MuseumRankPipeline,
    default_policy_config_path,
    default_sample_path,
    main as cli_main,
)
from exhibit_feed_rank.closing_decay_boost import (
    ClosingDecayBoostService,
    count_adjacent_hall_violations,
    hall_multiset_feasible,
)
from exhibit_feed_rank.closing_decay_boost.contracts import (
    ClosingScheduleResult,
    ScheduleRankedExhibit,
)
from exhibit_feed_rank.crowd_cap_arbiter import (
    HALL_CROWD_YIELD_RULE_NAME,
    ArbitrationAction,
    CrowdCapArbiterService,
    RulePriority,
)
from exhibit_feed_rank.crowd_cap_arbiter.contracts import (
    ArbitratedExhibit,
    ArbitrationDecision,
)
from exhibit_feed_rank.curator_quota_book import (
    GalleryQuotaPolicy,
    QuotaUpdateRequest,
    ThemeSlotAllocation,
)
from exhibit_feed_rank.core.gallery_wal_db import GalleryWalStore
from exhibit_feed_rank.gallery_feature_pack import (
    ExhibitCandidate,
    GalleryFeaturePackService,
    VisitorContext,
)
from exhibit_feed_rank.server import create_server
from exhibit_feed_rank.theme_window_mixer.contracts import (
    MixedExhibitItem,
    ThemeMixReport,
)
from exhibit_feed_rank.visit_rank_recorder import VisitRankRecorderService


def _http_json(url: str, method: str = "GET", payload: dict | None = None) -> tuple[int, dict]:
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


def _policy(
    version: int = 1,
    hall_caps: dict[str, int] | None = None,
    threshold: float = 0.9,
    multiplier: float = 0.6,
    adjacency: bool = True,
    total_slots: int = 8,
) -> GalleryQuotaPolicy:
    return GalleryQuotaPolicy(
        policy_id="museum-hall-test",
        version=version,
        total_slots=total_slots,
        window_size=3,
        max_per_theme_in_window=1,
        hall_caps=hall_caps or {"hall_y": 100, "hall_west_02": 120},
        theme_weights={"calligraphy": 0.25, "bronze": 0.25, "ceramic": 0.25, "digital_art": 0.25},
        updated_by="tester",
        updated_at="2026-01-01T00:00:00+00:00",
        reason="hall scheduling test",
        hall_crowd_yield_threshold=threshold,
        hall_yield_score_multiplier=multiplier,
        hall_adjacency_required=adjacency,
    )


def _candidate(exhibit_id: str, **overrides) -> ExhibitCandidate:
    base = {
        "exhibit_id": exhibit_id,
        "title": exhibit_id,
        "theme": "bronze",
        "hall_id": "hall_y",
        "recall_channel": "editorial",
        "channel_raw_score": 90.0,
        "historical_ctr": 0.28,
        "booking_rate": 0.45,
        "avg_dwell_minutes": 40.0,
        "walk_minutes_from_gate": 6.0,
        "days_to_close": 5.0,
        "days_since_open": 20.0,
        "daily_impressions": 3000,
        "hall_live_visitors": 90,
        "hall_capacity": 100,
        "is_emergency_closed": False,
        "curator_priority_tier": 0,
        "requires_timed_entry": False,
        "audio_guide_available": True,
    }
    base.update(overrides)
    return ExhibitCandidate(**base)


def _mixed_item(
    exhibit_id: str,
    theme: str,
    hall_id: str,
    blended_score: float,
    slot_index: int = 1,
    policy_version: int = 1,
) -> MixedExhibitItem:
    cand = ExhibitCandidate(
        exhibit_id=exhibit_id,
        title=f"Title {exhibit_id}",
        theme=theme,
        hall_id=hall_id,
        recall_channel="editorial",
        channel_raw_score=80.0,
        historical_ctr=0.20,
        booking_rate=0.35,
        avg_dwell_minutes=35.0,
        walk_minutes_from_gate=6.0,
        days_to_close=10.0,
        days_since_open=20.0,
        daily_impressions=3000,
        hall_live_visitors=50,
        hall_capacity=180,
    )
    scored = ScoredExhibit(
        exhibit_id=exhibit_id,
        theme=theme,
        hall_id=hall_id,
        recall_channel="editorial",
        channel_raw_score=80.0,
        raw_logit=0.4,
        calibrated_logit=0.3,
        booking_prob=blended_score,
        ranking_attention_weight=0.2,
        uncertainty_entropy=0.8,
        abstained=False,
        abstention_reason=None,
        quality_flags=(),
        candidate=cand,
    )
    decision = ArbitrationDecision(
        exhibit_id=exhibit_id,
        hall_id=hall_id,
        action=ArbitrationAction.ALLOW,
        winning_rule="P9_DEFAULT_ALLOW",
        winning_priority=0,
        triggered_rules=(),
        conflict_resolved=False,
        adjusted_score=blended_score,
        effective_hall_cap=180,
        hall_live_visitors=50,
        hall_occupancy_ratio=50 / 180.0,
        policy_version=policy_version,
        reason="ok",
    )
    return MixedExhibitItem(
        slot_index=slot_index,
        exhibit_id=exhibit_id,
        theme=theme,
        hall_id=hall_id,
        recall_channel="editorial",
        raw_channel_score=80.0,
        calibrated_channel_score=0.5,
        arbitrated_ctr_score=blended_score,
        blended_score=blended_score,
        window_theme_count=1,
        quota_bucket_used=1,
        quota_bucket_limit=2,
        diversity_deferred=False,
        policy_version=policy_version,
        arbitrated=ArbitratedExhibit(scored=scored, decision=decision),
    )


def _mix_report(items: tuple[MixedExhibitItem, ...], total_slots: int = 6) -> ThemeMixReport:
    return ThemeMixReport(
        policy_version=1,
        window_size=3,
        max_per_theme_in_window=1,
        total_slots=total_slots,
        target_theme_quota={},
        actual_theme_counts={},
        items=items,
        overflow_items=(),
        window_violations=0,
        channel_stats=(),
    )


def _schedule_item_for_reconcile(
    pos: int, exhibit_id: str, theme: str, hall_id: str, policy_version: int = 2
) -> ScheduleRankedExhibit:
    mixed = _mixed_item(exhibit_id, theme, hall_id, 0.8 - pos * 0.05, slot_index=pos,
                        policy_version=policy_version)
    return ScheduleRankedExhibit(
        rank_position=pos,
        exhibit_id=exhibit_id,
        title=exhibit_id,
        theme=theme,
        hall_id=hall_id,
        recall_channel="editorial",
        base_mixed_score=0.8,
        closing_boost=0.0,
        cold_start_boost=0.0,
        final_schedule_score=0.9 - pos * 0.05,
        days_to_close=10.0,
        days_since_open=20.0,
        daily_impressions=3000,
        is_closing_soon=False,
        is_cold_start_protected=False,
        policy_version=policy_version,
        mixed_item=mixed,
    )


class TestHallLayoutHelpers(unittest.TestCase):
    def test_adjacent_counter_and_feasibility(self) -> None:
        self.assertEqual(count_adjacent_hall_violations(["A", "B", "A"]), 0)
        self.assertEqual(count_adjacent_hall_violations(["A", "A", "B", "B"]), 2)
        self.assertTrue(hall_multiset_feasible(["A", "B", "A", "C"]))  # A=2 <= 2
        self.assertFalse(hall_multiset_feasible(["A", "A", "A", "B"]))  # A=3 > 2
        self.assertTrue(hall_multiset_feasible(["A"]))
        self.assertTrue(hall_multiset_feasible(()))


class TestHallCrowdYieldRule(unittest.TestCase):
    def setUp(self) -> None:
        self.packer = GalleryFeaturePackService()
        self.scorer = BookingCtrScorerService()
        self.arbiter = CrowdCapArbiterService()
        self.visitor = VisitorContext(
            visitor_id="vis_hall_yield",
            preferred_themes=("digital_art",),
            max_walk_minutes=20.0,
            party_size=1,
        )

    def _score(self, cand: ExhibitCandidate):
        pack = self.packer.pack_visitor_candidates(self.visitor, [cand])
        return self.scorer.score_packed_features(pack).scored_items[0]

    def test_ninety_percent_occupancy_triggers_demote_yield(self) -> None:
        cand = _candidate("exh_yield_90", hall_live_visitors=90, hall_capacity=100)
        scored = self._score(cand)
        result = self.arbiter.evaluate_single(scored, _policy(), party_size=1)
        decision = result.decision
        self.assertEqual(decision.action, ArbitrationAction.DEMOTE)
        self.assertEqual(decision.winning_rule, HALL_CROWD_YIELD_RULE_NAME)
        self.assertEqual(decision.winning_priority, int(RulePriority.P3_HALL_CROWD_YIELD_DEMOTE))
        self.assertAlmostEqual(decision.hall_occupancy_ratio, 0.9, places=6)
        self.assertLess(decision.adjusted_score, scored.booking_prob)
        match = next(r for r in decision.triggered_rules if r.rule_name == HALL_CROWD_YIELD_RULE_NAME)
        self.assertEqual(match.score_multiplier, 0.6)
        self.assertIn("waitlist", match.detail)

    def test_below_ninety_percent_does_not_trigger_yield(self) -> None:
        cand = _candidate("exh_yield_89", hall_live_visitors=89, hall_capacity=100)
        scored = self._score(cand)
        result = self.arbiter.evaluate_single(scored, _policy())
        self.assertEqual(result.decision.action, ArbitrationAction.ALLOW)
        self.assertEqual(result.decision.winning_rule, "P9_DEFAULT_ALLOW")
        self.assertNotIn(
            HALL_CROWD_YIELD_RULE_NAME,
            {r.rule_name for r in result.decision.triggered_rules},
        )

    def test_yield_threshold_and_multiplier_are_policy_configurable(self) -> None:
        cand = _candidate("exh_yield_cfg", hall_live_visitors=85, hall_capacity=100)
        scored = self._score(cand)
        # 85% crosses a configured 80% threshold with a stronger 0.3 multiplier.
        res_loose = self.arbiter.evaluate_single(
            scored, _policy(threshold=0.8, multiplier=0.3)
        )
        self.assertEqual(res_loose.decision.winning_rule, HALL_CROWD_YIELD_RULE_NAME)
        self.assertAlmostEqual(
            res_loose.decision.adjusted_score, scored.booking_prob * 0.3, places=6
        )
        # 85% does not cross a 95% threshold.
        res_tight = self.arbiter.evaluate_single(scored, _policy(threshold=0.95))
        self.assertEqual(res_tight.decision.winning_rule, "P9_DEFAULT_ALLOW")

    def test_yield_demote_yields_to_higher_priority_veto_rules(self) -> None:
        # 114/120 = 95% with a large party and timed entry -> P3 headroom veto wins.
        cand = _candidate(
            "exh_yield_p3",
            hall_id="hall_west_02",
            hall_live_visitors=114,
            hall_capacity=120,
            requires_timed_entry=True,
        )
        scored = self._score(cand)
        result = self.arbiter.evaluate_single(scored, _policy(), party_size=5, max_walk_minutes=15.0)
        self.assertEqual(result.decision.action, ArbitrationAction.VETO)
        self.assertEqual(result.decision.winning_rule, "P3_TIMED_ENTRY_HEADROOM_VETO")
        self.assertIn(
            HALL_CROWD_YIELD_RULE_NAME,
            {r.rule_name for r in result.decision.triggered_rules},
        )

        # Over physical cap -> P1 fire-code veto still strictly dominates the yield demote.
        cand_over = _candidate(
            "exh_yield_p1", hall_live_visitors=121, hall_capacity=120,
            hall_id="hall_west_02", curator_priority_tier=2,
        )
        scored_over = self._score(cand_over)
        result_over = self.arbiter.evaluate_single(scored_over, _policy(), party_size=1)
        self.assertEqual(result_over.decision.action, ArbitrationAction.VETO)
        self.assertEqual(result_over.decision.winning_rule, "P1_FIRE_CODE_HALL_CAP")


class TestHallAdjacencyFinalOrder(unittest.TestCase):
    def setUp(self) -> None:
        self.service = ClosingDecayBoostService()

    def test_diverse_halls_never_adjacent_and_theme_window_preserved(self) -> None:
        items = (
            _mixed_item("a1", "calligraphy", "hall_A", 0.90, 1),
            _mixed_item("b1", "bronze", "hall_B", 0.85, 2),
            _mixed_item("c1", "ceramic", "hall_C", 0.80, 3),
            _mixed_item("d1", "digital_art", "hall_D", 0.75, 4),
            _mixed_item("a2", "calligraphy", "hall_A", 0.70, 5),
            _mixed_item("b2", "bronze", "hall_B", 0.65, 6),
        )
        schedule = self.service.apply_temporal_boost(_mix_report(items, total_slots=6))
        halls = [it.hall_id for it in schedule.ranked_items]
        self.assertEqual(count_adjacent_hall_violations(halls), 0, f"adjacent halls: {halls}")
        self.assertTrue(schedule.hall_adjacency_preserved)
        self.assertEqual(schedule.hall_adjacency_violations, 0)
        self.assertTrue(schedule.window_preserved)
        self.assertEqual(
            {it.exhibit_id for it in schedule.ranked_items},
            {"a1", "b1", "c1", "d1", "a2", "b2"},
        )
        # Positions are contiguous 1..N.
        self.assertEqual([it.rank_position for it in schedule.ranked_items], list(range(1, 7)))

    def test_all_same_hall_is_infeasible_but_completes_safely(self) -> None:
        items = (
            _mixed_item("c1", "calligraphy", "hall_only", 0.65, 1),
            _mixed_item("c2", "calligraphy", "hall_only", 0.63, 2),
            _mixed_item("b1", "bronze", "hall_only", 0.55, 3),
            _mixed_item("k1", "ceramic", "hall_only", 0.52, 4),
        )
        schedule = self.service.apply_temporal_boost(_mix_report(items, total_slots=4))
        self.assertEqual(len(schedule.ranked_items), 4)
        # Every adjacent pair shares the only hall -> 3 unavoidable stacks, no crash.
        self.assertEqual(schedule.hall_adjacency_violations, 3)
        self.assertFalse(schedule.hall_adjacency_preserved)
        # Theme diversity remains enforced by the legacy greedy order.
        self.assertTrue(schedule.window_preserved)

    def test_adjacency_constraint_can_be_disabled(self) -> None:
        items = (
            _mixed_item("h1", "bronze", "hall_only", 0.9, 1),
            _mixed_item("h2", "ceramic", "hall_only", 0.8, 2),
        )
        schedule = self.service.apply_temporal_boost(
            _mix_report(items, total_slots=2), hall_adjacency_required=False
        )
        self.assertFalse(schedule.hall_adjacency_required)
        self.assertEqual(schedule.hall_adjacency_violations, 0)


class TestHallAdjacencyReconciliation(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="hall_rec_test_")
        self.store = GalleryWalStore(Path(self._tmp.name) / "hall_rec.db")
        self.recorder = VisitRankRecorderService(self.store)
        self.policy = _policy(version=2, total_slots=4)
        self.allocation = ThemeSlotAllocation(
            policy_version=2,
            total_slots=4,
            allocations={"calligraphy": 1, "bronze": 1, "ceramic": 1, "digital_art": 1},
            exact_shares={}, remainders={}, conservation_delta=0,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _report(self, items: tuple[ScheduleRankedExhibit, ...]):
        schedule = ClosingScheduleResult(
            policy_version=2,
            ranked_items=items,
            closing_soon_count=0,
            cold_start_protected_count=0,
            window_preserved=True,
            window_size=3,
            max_per_theme_in_window=1,
            total_slots=4,
            cold_start_promoted_ids=(),
        )
        return self.recorder.preview_reconciliation("b_hall", "vis_hall", schedule, self.policy, self.allocation)

    def test_new_hall_check_passes_on_de_stacked_schedule_and_distribution_is_built(self) -> None:
        items = (
            _schedule_item_for_reconcile(1, "e1", "calligraphy", "hall_A"),
            _schedule_item_for_reconcile(2, "e2", "bronze", "hall_B"),
            _schedule_item_for_reconcile(3, "e3", "ceramic", "hall_C"),
            _schedule_item_for_reconcile(4, "e4", "digital_art", "hall_D"),
        )
        report = self._report(items)
        by_name = {c.name: c for c in report.checks}
        self.assertIn("hall_adjacency_no_consecutive_stack", by_name)
        self.assertTrue(by_name["hall_adjacency_no_consecutive_stack"].passed)
        self.assertTrue(report.all_passed)
        self.assertEqual(report.hall_adjacency_violations, 0)
        self.assertEqual(set(report.hall_distribution), {"hall_A", "hall_B", "hall_C", "hall_D"})
        self.assertEqual(report.hall_distribution["hall_A"]["selected_count"], 1)
        self.assertEqual(report.hall_distribution["hall_A"]["positions"], [1])

    def test_feasible_but_stacked_schedule_fails_hall_check(self) -> None:
        # halls [A, A, B, C] is rearrangeable (A count 2 <= ceil(4/2)=2) but positions 1-2 stack.
        items = (
            _schedule_item_for_reconcile(1, "e1", "calligraphy", "hall_A"),
            _schedule_item_for_reconcile(2, "e2", "bronze", "hall_A"),
            _schedule_item_for_reconcile(3, "e3", "ceramic", "hall_B"),
            _schedule_item_for_reconcile(4, "e4", "digital_art", "hall_C"),
        )
        report = self._report(items)
        hall_check = {c.name: c for c in report.checks}["hall_adjacency_no_consecutive_stack"]
        self.assertFalse(hall_check.passed)
        self.assertFalse(report.all_passed)
        self.assertEqual(report.hall_adjacency_violations, 1)

    def test_structurally_impossible_single_hall_passes_with_safe_detail(self) -> None:
        items = (
            _schedule_item_for_reconcile(1, "e1", "calligraphy", "hall_only"),
            _schedule_item_for_reconcile(2, "e2", "bronze", "hall_only"),
            _schedule_item_for_reconcile(3, "e3", "ceramic", "hall_only"),
            _schedule_item_for_reconcile(4, "e4", "digital_art", "hall_only"),
        )
        report = self._report(items)
        hall_check = {c.name: c for c in report.checks}["hall_adjacency_no_consecutive_stack"]
        self.assertTrue(hall_check.passed)  # unavoidable stack -> safe degradation, not a false failure
        self.assertTrue(report.all_passed)
        self.assertEqual(report.hall_adjacency_violations, 3)


class TestPipelineHallConvergence(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="hall_e2e_")
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = self.tmp_dir / "hall_convergence.db"
        self.policy_path = default_policy_config_path()
        self.payload = json.loads(
            default_sample_path("exhibit_candidates_normal.json").read_text(encoding="utf-8")
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_demo_pipeline_de_stacks_and_persists_hall_distribution(self) -> None:
        pipeline = MuseumRankPipeline(db_path=self.db_path, policy_config_path=self.policy_path)
        result = pipeline.run_rerank(self.payload)

        halls = [it["hall_id"] for it in result["schedule"]["ranked_items"]]
        self.assertEqual(
            count_adjacent_hall_violations(halls), 0, f"adjacent same-hall stack: {halls}"
        )
        hd = result["hall_distribution"]
        self.assertEqual(hd["adjacent_same_hall_pairs"], 0)
        self.assertTrue(hd["adjacency_preserved"])
        self.assertEqual(hd["yield_threshold"], 0.9)
        self.assertTrue(result["reconciliation"]["all_passed"])
        hall_check = next(
            c for c in result["reconciliation"]["checks"]
            if c["name"] == "hall_adjacency_no_consecutive_stack"
        )
        self.assertTrue(hall_check["passed"])

        # The distribution is synchronously persisted in the WAL reconciliation ledger.
        ledger = pipeline.recorder_service.fetch_ledger(result["batch_id"])
        self.assertIsNotNone(ledger)
        assert ledger is not None
        self.assertEqual(ledger.policy_version, result["policy_version"])
        self.assertIn("hall_south_digital", ledger.reconciliation.hall_distribution)
        total = sum(e["selected_count"] for e in ledger.reconciliation.hall_distribution.values())
        self.assertEqual(total, len(ledger.ranked_items))
        # Ledger JSON round-trip through the HTTP-facing dict also carries the section.
        ledger_dict = ledger.to_dict()
        self.assertIn("hall_distribution", ledger_dict["reconciliation"])
        self.assertEqual(
            ledger_dict["reconciliation"]["hall_adjacency_violations"], 0
        )

    def test_lowering_hall_cap_across_ninety_percent_converges_and_yields_waitlist(self) -> None:
        pipeline = MuseumRankPipeline(db_path=self.db_path, policy_config_path=self.policy_path)

        run_v1 = pipeline.run_rerank(self.payload)
        self.assertEqual(run_v1["policy_version"], 1)
        self.assertEqual(run_v1["hall_distribution"]["yield_demoted_exhibit_ids"], [])

        # Curator ledger lowers hall_south_digital 220 -> 160 (live=145 => 90.6%) and bumps v2.
        update = pipeline.quota_service.update_policy_optimistic(
            QuotaUpdateRequest(
                policy_id=pipeline.quota_service.policy_id,
                expected_version=1,
                hall_caps={"hall_south_digital": 160},
                updated_by="chief_curator",
                reason="south digital hall 90% crowd yield",
            )
        )
        self.assertEqual(update.policy.version, 2)
        self.assertEqual(update.policy.hall_caps["hall_south_digital"], 160)

        run_v2 = pipeline.run_rerank(self.payload)
        self.assertEqual(run_v2["policy_version"], 2)
        self.assertEqual(run_v2["reconciliation"]["policy_version"], 2)
        self.assertTrue(run_v2["reconciliation"]["all_passed"])

        hd = run_v2["hall_distribution"]
        self.assertEqual(hd["adjacent_same_hall_pairs"], 0)
        # Both south-hall candidates cross the 90% line and are demoted by the M3 rule.
        self.assertIn("exh_dunhuang_light_07", hd["yield_demoted_exhibit_ids"])
        self.assertIn("exh_astro_vault_08", hd["yield_demoted_exhibit_ids"])
        # The weaker south exhibit is the M4 overflow/waitlist item and explicitly yields.
        self.assertEqual(hd["waitlist_yielded_exhibit_ids"], ["exh_astro_vault_08"])

        south = hd["halls"]["hall_south_digital"]
        self.assertTrue(south["at_yield_threshold"])
        self.assertAlmostEqual(south["occupancy_ratio_peak"], 145 / 160.0, places=5)
        self.assertEqual(south["effective_hall_cap"], 160)

        # The v2 distribution is in the persisted ledger with yield lineage.
        ledger = pipeline.recorder_service.fetch_ledger(run_v2["batch_id"])
        self.assertIsNotNone(ledger)
        assert ledger is not None
        self.assertEqual(ledger.policy_version, 2)
        self.assertIn("exh_astro_vault_08", ledger.reconciliation.hall_waitlist_yielded_ids)
        self.assertIn("exh_dunhuang_light_07", ledger.reconciliation.hall_yield_demoted_ids)
        self.assertTrue(ledger.reconciliation.hall_distribution["hall_south_digital"][
            "at_yield_threshold"
        ])

        # The revision audit trail recorded the cap change with the version jump.
        revisions = pipeline.quota_service.list_revisions(limit=5)
        self.assertIn(2, [r.to_version for r in revisions])

    def test_yield_threshold_update_propagates_from_quota_ledger_to_arbiter(self) -> None:
        pipeline = MuseumRankPipeline(db_path=self.db_path, policy_config_path=self.policy_path)
        # Tighten the south cap AND raise the yield threshold to 0.95 in the same v2 update:
        # 145/160 = 90.6% now stays below the threshold -> no hall-yield demotions.
        pipeline.quota_service.update_policy_optimistic(
            QuotaUpdateRequest(
                policy_id=pipeline.quota_service.policy_id,
                expected_version=1,
                hall_caps={"hall_south_digital": 160},
                hall_crowd_yield_threshold=0.95,
            )
        )
        run_high = pipeline.run_rerank(self.payload)
        self.assertEqual(run_high["policy_version"], 2)
        self.assertEqual(run_high["hall_distribution"]["yield_threshold"], 0.95)
        self.assertEqual(run_high["hall_distribution"]["yield_demoted_exhibit_ids"], [])

        # Lower the threshold back to 0.9 via CAS v2 -> v3; the same occupancy now triggers.
        pipeline.quota_service.update_policy_optimistic(
            QuotaUpdateRequest(
                policy_id=pipeline.quota_service.policy_id,
                expected_version=2,
                hall_crowd_yield_threshold=0.9,
            )
        )
        run_low = pipeline.run_rerank(self.payload)
        self.assertEqual(run_low["policy_version"], 3)
        self.assertIn("exh_astro_vault_08", run_low["hall_distribution"]["yield_demoted_exhibit_ids"])


class TestHallSchedulingHttpAndCli(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="hall_http_")
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = self.tmp_dir / "hall_http.db"
        self.policy_path = default_policy_config_path()
        self.payload = json.loads(
            default_sample_path("exhibit_candidates_normal.json").read_text(encoding="utf-8")
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_http_rerank_and_quota_entries_deliver_distribution(self) -> None:
        server = create_server(
            host="127.0.0.1", port=0, db_path=self.db_path, policy_config_path=self.policy_path
        )
        port = server.server_address[1]
        base = f"http://127.0.0.1:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            st, health = _http_json(f"{base}/healthz")
            self.assertEqual(st, 200)
            self.assertEqual(health["policy_version"], 1)

            st, reranked = _http_json(f"{base}/api/rerank", method="POST", payload=self.payload)
            self.assertEqual(st, 200)
            halls = [it["hall_id"] for it in reranked["schedule"]["ranked_items"]]
            self.assertEqual(count_adjacent_hall_violations(halls), 0)
            self.assertEqual(reranked["hall_distribution"]["adjacent_same_hall_pairs"], 0)
            batch_id = reranked["batch_id"]

            # Quota entry delivers the hall scheduling policy and the latest ledger distribution.
            st, quota = _http_json(f"{base}/api/quota")
            self.assertEqual(st, 200)
            self.assertEqual(quota["hall_scheduling"]["crowd_yield_threshold"], 0.9)
            self.assertTrue(quota["policy"]["hall_adjacency_required"])
            latest = quota["latest_hall_distribution"]
            self.assertIsNotNone(latest)
            assert latest is not None
            self.assertEqual(latest["batch_id"], batch_id)
            self.assertEqual(latest["policy_version"], 1)
            self.assertIn("hall_south_digital", latest["hall_distribution"])

            # Ledger entry serves the persisted distribution and the new invariant check.
            st, ledger = _http_json(f"{base}/api/ledgers/{batch_id}")
            self.assertEqual(st, 200)
            check_names = {c["name"] for c in ledger["reconciliation"]["checks"]}
            self.assertIn("hall_adjacency_no_consecutive_stack", check_names)
            self.assertIn("hall_distribution", ledger["reconciliation"])

            # Quota update accepts the new hall-scheduling knobs and bumps the version.
            st, upd = _http_json(
                f"{base}/api/quota/update",
                method="POST",
                payload={
                    "expected_version": 1,
                    "hall_caps": {"hall_south_digital": 160},
                    "crowd_yield_threshold": 0.9,
                    "adjacency_required": True,
                    "reason": "http hall convergence",
                },
            )
            self.assertEqual(st, 200, upd)
            self.assertEqual(upd["policy"]["version"], 2)
            self.assertEqual(upd["policy"]["hall_caps"]["hall_south_digital"], 160)
            self.assertEqual(upd["policy"]["hall_crowd_yield_threshold"], 0.9)

            st, quota_v2 = _http_json(f"{base}/api/quota")
            self.assertEqual(st, 200)
            self.assertEqual(quota_v2["policy"]["version"], 2)
            self.assertEqual(quota_v2["hall_scheduling"]["crowd_yield_threshold"], 0.9)

            # A fresh rerank under v2 converges and the quota entry's latest distribution follows.
            st, reranked_v2 = _http_json(f"{base}/api/rerank", method="POST", payload=self.payload)
            self.assertEqual(st, 200)
            self.assertEqual(reranked_v2["policy_version"], 2)
            self.assertIn(
                "exh_astro_vault_08",
                reranked_v2["hall_distribution"]["waitlist_yielded_exhibit_ids"],
            )
            st, quota_after = _http_json(f"{base}/api/quota")
            self.assertEqual(quota_after["latest_hall_distribution"]["batch_id"],
                             reranked_v2["batch_id"])
            self.assertEqual(quota_after["latest_hall_distribution"]["policy_version"], 2)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

    def test_cli_update_quota_sets_hall_scheduling_knobs(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(
                [
                    "--db", str(self.db_path),
                    "update-quota",
                    "--expected-version", "1",
                    "--crowd-yield-threshold", "0.82",
                    "--yield-score-multiplier", "0.45",
                    "--no-hall-adjacency",
                    "--reason", "cli hall knobs",
                ]
            )
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        self.assertEqual(parsed["policy"]["version"], 2)
        self.assertAlmostEqual(parsed["policy"]["hall_crowd_yield_threshold"], 0.82)
        self.assertAlmostEqual(parsed["policy"]["hall_yield_score_multiplier"], 0.45)
        self.assertFalse(parsed["policy"]["hall_adjacency_required"])


if __name__ == "__main__":
    unittest.main()
