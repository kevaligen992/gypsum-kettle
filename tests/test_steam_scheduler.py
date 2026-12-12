"""Independent unit tests for steam_scheduler microbatch accumulation, clipping, and decay."""

from __future__ import annotations

from decimal import Decimal
import unittest

from gypsum_kettle.calcine_merge.contracts import ReducedPurityReport
from gypsum_kettle.kiln_registry import KilnRegistryService, KilnRuleVersion, OptimisticLockError
from gypsum_kettle.steam_scheduler import (
    ScheduleConfig,
    StaleVersionAccumError,
    SteamSchedulerService,
)


def _report(lot: str, purity: str, feed: str = "20.000000", ver: str = "v1") -> ReducedPurityReport:
    return ReducedPurityReport(
        calcine_lot=lot, kettle_id="KETTLE-01", rule_version=ver, active_count=4,
        padding_ignored=0, choked_ignored=0, hemihydrate_pct=Decimal(purity),
        anhydrite_pct=Decimal("1.20"), purity_std_pct=Decimal("0.05"),
        total_feed_tph=Decimal(feed), canonical_digest=f"dig-{lot}",
    )


class TestSteamScheduler(unittest.TestCase):
    def setUp(self) -> None:
        self.reg = KilnRegistryService(":memory:")
        self.reg.register_rule_version(KilnRuleVersion("v1", "KETTLE-01", base_steam_bar=4.2), activate=True)
        self.cfg = ScheduleConfig(target_accum_steps=2, max_step_bar=Decimal("0.30"), decay_rate=0.1)
        self.sched = SteamSchedulerService(self.reg, self.cfg)

    def tearDown(self) -> None:
        self.reg.close()

    def test_two_microbatches_match_single_equivalent_full_batch_step(self) -> None:
        self.sched.accumulate_microbatch(_report("LOT-A", "93.500000", "15.000000"))
        self.assertIsNone(self.sched.apply_steam_step("KETTLE-01"))
        self.sched.accumulate_microbatch(_report("LOT-B", "94.500000", "15.000000"))
        micro_dec = self.sched.apply_steam_step("KETTLE-01")
        self.assertIsNotNone(micro_dec)

        reg2 = KilnRegistryService(":memory:")
        try:
            reg2.register_rule_version(KilnRuleVersion("v1", "KETTLE-01", base_steam_bar=4.2), activate=True)
            sched2 = SteamSchedulerService(reg2, ScheduleConfig(target_accum_steps=1, max_step_bar=Decimal("0.30"), decay_rate=0.1))
            sched2.accumulate_microbatch(_report("LOT-AB", "94.000000", "30.000000"))
            full_dec = sched2.apply_steam_step("KETTLE-01")
            assert micro_dec is not None and full_dec is not None
            self.assertEqual(micro_dec.next_steam_bar, full_dec.next_steam_bar)
            self.assertEqual(micro_dec.updated_purity_ema, full_dec.updated_purity_ema)
        finally:
            reg2.close()

    def test_large_thermal_shock_is_clipped_to_max_step_bar(self) -> None:
        sched = SteamSchedulerService(self.reg, ScheduleConfig(target_accum_steps=1, max_step_bar=Decimal("0.25")))
        sched.accumulate_microbatch(_report("LOT-SHOCK", "84.000000", "25.000000"))
        dec = sched.apply_steam_step("KETTLE-01")
        self.assertIsNotNone(dec)
        assert dec is not None
        self.assertTrue(dec.was_clipped)
        self.assertEqual(dec.clipped_delta_bar, Decimal("0.25"))

    def test_decay_schedule_reduces_step_magnitude_monotonically(self) -> None:
        sched = SteamSchedulerService(self.reg, ScheduleConfig(target_accum_steps=1, decay_rate=0.2, min_decay=0.1))
        decays = []
        for idx in range(3):
            sched.accumulate_microbatch(_report(f"LOT-D{idx}", "93.800000", "20.000000"))
            dec = sched.apply_steam_step("KETTLE-01")
            assert dec is not None
            decays.append(dec.decay_factor)
        self.assertGreater(decays[0], decays[1])
        self.assertGreater(decays[1], decays[2])

    def test_stale_version_microbatch_is_rejected_and_dirty_accum_isolated(self) -> None:
        self.sched.accumulate_microbatch(_report("LOT-V1", "93.900000", "12.000000", ver="v1"))
        self.reg.register_rule_version(KilnRuleVersion("v2", "KETTLE-01", base_steam_bar=4.4), activate=True)

        with self.assertRaises(StaleVersionAccumError):
            self.sched.accumulate_microbatch(_report("LOT-V1-LATE", "93.900000", "12.000000", ver="v1"))
        with self.assertRaises(StaleVersionAccumError):
            self.sched.accumulate_microbatch(_report("LOT-V2", "94.100000", "12.000000", ver="v2"))

        self.sched.flush_accumulator("KETTLE-01")
        st = self.sched.accumulate_microbatch(_report("LOT-V2", "94.100000", "12.000000", ver="v2"))
        self.assertEqual(st.rule_version, "v2")
        self.assertEqual(st.microbatch_steps, 1)

    def test_stale_expected_revision_triggers_optimistic_lock_error(self) -> None:
        sched = SteamSchedulerService(self.reg, ScheduleConfig(target_accum_steps=1))
        sched.accumulate_microbatch(_report("LOT-CAS", "94.100000", "10.000000"))
        with self.assertRaises(OptimisticLockError):
            sched.apply_steam_step("KETTLE-01", expected_revision=999)

    def test_steam_target_is_clamped_within_safe_boiler_envelope(self) -> None:
        cfg = ScheduleConfig(target_accum_steps=1, max_step_bar=Decimal("2.00"), max_steam_bar=Decimal("4.40"))
        sched = SteamSchedulerService(self.reg, cfg)
        sched.accumulate_microbatch(_report("LOT-ENV", "85.000000", "20.000000"))
        dec = sched.apply_steam_step("KETTLE-01")
        assert dec is not None
        self.assertEqual(dec.next_steam_bar, Decimal("4.40"))


if __name__ == "__main__":
    unittest.main()
