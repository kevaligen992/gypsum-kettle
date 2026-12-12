"""Tests for restart recovery, system-arbitrated early adjustment, and gap suppression.

Covers the requirements that:
* after a restart the half-furnace thermal load resumes from the WAL snapshot and produces a
  steam-adjustment ledger identical to an uninterrupted run;
* a wet-feed shock allows an early steam step before the microbatch quota is full, while a
  pending missing report (gap) suppresses early adjustment to prevent valve oscillation;
* routine feed fluctuation below the shock threshold never triggers an early step;
* snapshots bound to a rolled-back version are rejected as dirty on recovery.
"""

from __future__ import annotations

from decimal import Decimal
import tempfile
import unittest
from pathlib import Path

from gypsum_kettle.calcine_merge.contracts import ReducedPurityReport
from gypsum_kettle.kiln_registry import KilnRegistryService, KilnRuleVersion
from gypsum_kettle.steam_scheduler import (
    EarlyAdjustBlockedError,
    EarlyAdjustPolicy,
    ScheduleConfig,
    SteamSchedulerService,
)


def _report(lot: str, purity: str, feed: str, kettle: str = "KETTLE-01", ver: str = "v1") -> ReducedPurityReport:
    return ReducedPurityReport(
        calcine_lot=lot, kettle_id=kettle, rule_version=ver, active_count=4,
        padding_ignored=0, choked_ignored=0, hemihydrate_pct=Decimal(purity),
        anhydrite_pct=Decimal("1.20"), purity_std_pct=Decimal("0.05"),
        total_feed_tph=Decimal(feed), canonical_digest=f"dig-{lot}-{kettle}",
    )


def _config() -> ScheduleConfig:
    return ScheduleConfig(
        target_accum_steps=3,
        max_step_bar=Decimal("0.30"),
        decay_rate=0.1,
        early_adjust_policy=EarlyAdjustPolicy(feed_shock_ratio=Decimal("0.25")),
    )


def _drive_continuous(scenario: str, db_path: str = ":memory:") -> list[dict]:
    """Run one full scenario without interruption and return the steam ledger as plain dicts."""
    reg = KilnRegistryService(db_path=db_path)
    reg.register_rule_version(KilnRuleVersion("v1", "KETTLE-01", base_steam_bar=4.2), activate=True)
    sched = SteamSchedulerService(reg, _config())
    if scenario == "shock":
        sched.accumulate_microbatch(_report("LOT-1", "93.8", "20.0"))       # seeds current feed 20
        sched.accumulate_microbatch(_report("LOT-2", "93.6", "30.0"))       # +50% wet-feed shock vs 20
        sched.apply_steam_step("KETTLE-01", early_feed_tph=Decimal("30.0"))
        # After the early step the accumulator resets; rebuild the full three-step quota.
        sched.accumulate_microbatch(_report("LOT-3", "93.7", "30.0"))
        sched.accumulate_microbatch(_report("LOT-4", "93.9", "30.0"))
        sched.accumulate_microbatch(_report("LOT-5", "94.0", "30.0"))
        sched.apply_steam_step("KETTLE-01")  # full quota
    else:  # gap scenario
        sched.accumulate_microbatch(_report("LOT-1", "93.8", "20.0"))
        sched.record_missing_cycle("KETTLE-01")                             # blocked/missing report
        # No early feed shock is even attempted while the gap is pending; a plain step is a no-op.
        assert sched.apply_steam_step("KETTLE-01") is None
        sched.accumulate_microbatch(_report("LOT-2", "93.6", "30.0"))       # gap clears on valid report
        sched.accumulate_microbatch(_report("LOT-3", "93.7", "30.0"))
        sched.apply_steam_step("KETTLE-01")
    steps = [s.to_dict() for s in reg.list_steam_steps("KETTLE-01")]
    reg.close()
    return steps


class TestRecoveryAndEarlyArbitration(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self._tmp.name) / "recovery.db")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_half_furnace_accumulator_resumes_after_restart_with_identical_ledger(self) -> None:
        continuous = _drive_continuous(scenario="shock")

        # Replay the same events on a separate durable database, restarting the scheduler mid-flight.
        shock_db = str(Path(self._tmp.name) / "shock.db")
        reg = KilnRegistryService(db_path=shock_db)
        try:
            reg.register_rule_version(KilnRuleVersion("v1", "KETTLE-01", base_steam_bar=4.2), activate=True)
            sched = SteamSchedulerService(reg, _config())
            sched.accumulate_microbatch(_report("LOT-1", "93.8", "20.0"))
            sched.accumulate_microbatch(_report("LOT-2", "93.6", "30.0"))

            # Simulate process restart: brand-new scheduler over the same durable WAL database.
            restarted = SteamSchedulerService(reg, _config())
            restored = restarted.recover_accumulator("KETTLE-01")
            self.assertIsNotNone(restored)
            assert restored is not None
            self.assertEqual(restored.microbatch_steps, 2)
            self.assertEqual(restored.last_valid_feed_tph, Decimal("20.0"))
            self.assertEqual(restored.current_feed_tph, Decimal("30.0"))
            self.assertEqual(restored.pending_lots, ("LOT-1", "LOT-2"))
            self.assertEqual(restored.accum_feed_weight, Decimal("50.000000"))

            restarted.apply_steam_step("KETTLE-01", early_feed_tph=Decimal("30.0"))
            restarted.accumulate_microbatch(_report("LOT-3", "93.7", "30.0"))
            restarted.accumulate_microbatch(_report("LOT-4", "93.9", "30.0"))
            restarted.accumulate_microbatch(_report("LOT-5", "94.0", "30.0"))
            restarted.apply_steam_step("KETTLE-01")
            recovered = [s.to_dict() for s in reg.list_steam_steps("KETTLE-01")]
        finally:
            reg.close()

        self.assertEqual(len(recovered), len(continuous))
        for left, right in zip(recovered, continuous):
            for field in (
                "step_index", "trigger", "mean_thermal_err_pct", "clipped_delta_bar", "decay_factor",
                "previous_steam_bar", "next_steam_bar", "updated_purity_ema", "pending_lots",
            ):
                self.assertEqual(left[field], right[field], f"field {field} diverges after recovery")

    def test_recovered_state_then_gap_scenario_matches_continuous_run(self) -> None:
        continuous = _drive_continuous(scenario="gap")

        gap_db = str(Path(self._tmp.name) / "gap.db")
        reg = KilnRegistryService(db_path=gap_db)
        try:
            reg.register_rule_version(KilnRuleVersion("v1", "KETTLE-01", base_steam_bar=4.2), activate=True)
            sched = SteamSchedulerService(reg, _config())
            sched.accumulate_microbatch(_report("LOT-1", "93.8", "20.0"))
            sched.record_missing_cycle("KETTLE-01")

            restarted = SteamSchedulerService(reg, _config())
            restored = restarted.recover_accumulator("KETTLE-01")
            self.assertIsNotNone(restored)
            assert restored is not None
            self.assertEqual(restored.gap_cycles, 1)
            self.assertEqual(restored.microbatch_steps, 1)
            # Gap must not move the feed baseline.
            self.assertEqual(restored.last_valid_feed_tph, Decimal("0"))
            self.assertEqual(restored.current_feed_tph, Decimal("20.0"))
            with self.assertRaises(EarlyAdjustBlockedError):
                restarted.apply_steam_step("KETTLE-01", early_feed_tph=Decimal("30.0"))

            restarted.accumulate_microbatch(_report("LOT-2", "93.6", "30.0"))
            restarted.accumulate_microbatch(_report("LOT-3", "93.7", "30.0"))
            # The gap cycle never counted as a microbatch step, so the quota completes on LOT-3.
            self.assertEqual(restarted.get_accumulator("KETTLE-01").microbatch_steps, 3)
            restarted.apply_steam_step("KETTLE-01")
            recovered = [s.to_dict() for s in reg.list_steam_steps("KETTLE-01")]
        finally:
            reg.close()

        self.assertEqual(recovered, continuous)

    def test_wet_feed_shock_allows_early_step_and_records_trigger(self) -> None:
        reg = KilnRegistryService(":memory:")
        try:
            reg.register_rule_version(KilnRuleVersion("v1", "KETTLE-01", base_steam_bar=4.2), activate=True)
            sched = SteamSchedulerService(reg, _config())
            sched.accumulate_microbatch(_report("LOT-1", "93.8", "20.0"))  # first cycle seeds baseline
            sched.accumulate_microbatch(_report("LOT-2", "93.7", "20.0"))  # steady cycle, quota not full

            verdict = sched.evaluate_early_adjust("KETTLE-01", Decimal("30.0"))
            self.assertTrue(verdict.allowed)
            self.assertEqual(verdict.trigger, "EARLY_WET_FEED_SHOCK")
            self.assertEqual(verdict.gap_cycles, 0)

            decision = sched.apply_steam_step("KETTLE-01", early_feed_tph=Decimal("30.0"))
            self.assertIsNotNone(decision)
            assert decision is not None
            self.assertEqual(decision.trigger, "EARLY_WET_FEED_SHOCK")
            self.assertEqual(decision.pending_lots, ("LOT-1", "LOT-2"))
            step_row = reg.list_steam_steps("KETTLE-01")[0]
            self.assertEqual(step_row.trigger, "EARLY_WET_FEED_SHOCK")
        finally:
            reg.close()

    def test_first_cycle_without_baseline_cannot_adjust_early(self) -> None:
        reg = KilnRegistryService(":memory:")
        try:
            reg.register_rule_version(KilnRuleVersion("v1", "KETTLE-01", base_steam_bar=4.2), activate=True)
            sched = SteamSchedulerService(reg, _config())
            sched.accumulate_microbatch(_report("LOT-1", "93.8", "20.0"))
            verdict = sched.evaluate_early_adjust("KETTLE-01", Decimal("40.0"))
            self.assertFalse(verdict.allowed)
            self.assertEqual(verdict.trigger, "BLOCKED_NO_BASELINE")
            self.assertEqual(reg.list_steam_steps("KETTLE-01"), [])
        finally:
            reg.close()

    def test_subthreshold_feed_change_does_not_adjust_early(self) -> None:
        reg = KilnRegistryService(":memory:")
        try:
            reg.register_rule_version(KilnRuleVersion("v1", "KETTLE-01", base_steam_bar=4.2), activate=True)
            sched = SteamSchedulerService(reg, _config())
            sched.accumulate_microbatch(_report("LOT-1", "93.8", "20.0"))
            sched.accumulate_microbatch(_report("LOT-2", "93.7", "20.0"))
            # +5% movement is well below the 25% shock threshold.
            verdict = sched.evaluate_early_adjust("KETTLE-01", Decimal("21.0"))
            self.assertFalse(verdict.allowed)
            self.assertEqual(verdict.trigger, "BLOCKED_STABLE")
            with self.assertRaises(EarlyAdjustBlockedError):
                sched.apply_steam_step("KETTLE-01", early_feed_tph=Decimal("21.0"))
            # No ledger movement and no valve action.
            self.assertEqual(reg.list_steam_steps("KETTLE-01"), [])
            self.assertEqual(reg.get_checkpoint("KETTLE-01").steam_target_bar, Decimal("4.2"))
        finally:
            reg.close()

    def test_pending_gap_suppresses_early_step_until_reports_catch_up(self) -> None:
        reg = KilnRegistryService(":memory:")
        try:
            reg.register_rule_version(KilnRuleVersion("v1", "KETTLE-01", base_steam_bar=4.2), activate=True)
            sched = SteamSchedulerService(reg, _config())
            sched.accumulate_microbatch(_report("LOT-1", "93.8", "20.0"))
            sched.accumulate_microbatch(_report("LOT-2", "93.7", "20.0"))
            gapped = sched.record_missing_cycle("KETTLE-01")
            self.assertEqual(gapped.gap_cycles, 1)

            verdict = sched.evaluate_early_adjust("KETTLE-01", Decimal("40.0"))  # huge shock, but gap pending
            self.assertFalse(verdict.allowed)
            self.assertEqual(verdict.trigger, "BLOCKED_GAP")
            with self.assertRaises(EarlyAdjustBlockedError):
                sched.apply_steam_step("KETTLE-01", early_feed_tph=Decimal("40.0"))
            self.assertEqual(reg.list_steam_steps("KETTLE-01"), [])

            # A valid report gathers the missing cycle; gap state clears.
            sched.accumulate_microbatch(_report("LOT-3", "93.6", "20.0"))
            self.assertEqual(sched.get_accumulator("KETTLE-01").gap_cycles, 0)
        finally:
            reg.close()

    def test_snapshot_from_rolled_back_version_is_rejected_on_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = str(Path(tmpdir) / "rollback.db")
            reg = KilnRegistryService(db_path=db_path)
            reg.register_rule_version(KilnRuleVersion("v1", "KETTLE-01", base_steam_bar=4.2), activate=True)
            sched = SteamSchedulerService(reg, _config())
            sched.accumulate_microbatch(_report("LOT-1", "93.8", "20.0"))
            reg.register_rule_version(KilnRuleVersion("v2", "KETTLE-01", base_steam_bar=4.4), activate=True)
            reg.close()

            reg2 = KilnRegistryService(db_path=db_path)
            try:
                sched2 = SteamSchedulerService(reg2, _config())
                self.assertIsNone(sched2.recover_accumulator("KETTLE-01"))
                self.assertIsNone(reg2.get_thermal_accum_snapshot("KETTLE-01"))
            finally:
                reg2.close()

    def test_full_quota_step_triggers_without_shock_and_marks_full_accum(self) -> None:
        reg = KilnRegistryService(":memory:")
        try:
            reg.register_rule_version(KilnRuleVersion("v1", "KETTLE-01", base_steam_bar=4.2), activate=True)
            sched = SteamSchedulerService(reg, _config())
            for idx in range(3):
                sched.accumulate_microbatch(_report(f"LOT-{idx}", "93.8", "20.0"))
            decision = sched.apply_steam_step("KETTLE-01")
            self.assertIsNotNone(decision)
            assert decision is not None
            self.assertEqual(decision.trigger, "FULL_ACCUM")
        finally:
            reg.close()


if __name__ == "__main__":
    unittest.main()
