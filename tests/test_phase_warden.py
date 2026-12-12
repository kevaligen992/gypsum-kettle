"""Independent unit tests for phase_warden drift gate, overburn quarantine, and rollback."""

from __future__ import annotations

from decimal import Decimal
import unittest

from gypsum_kettle.calcine_merge.contracts import ChamberPurityBreakdown, ReducedPurityReport
from gypsum_kettle.kiln_registry import KilnRegistryService, KilnRuleVersion
from gypsum_kettle.phase_warden import (
    PhaseWardenError,
    PhaseWardenService,
    StaleVersionRejectedError,
)
from gypsum_kettle.steam_scheduler import ScheduleConfig, SteamSchedulerService


def _lot_report(lot: str, breakdowns: tuple[ChamberPurityBreakdown, ...], overall_p: str, overall_a: str, ver: str = "v1") -> ReducedPurityReport:
    return ReducedPurityReport(
        calcine_lot=lot, kettle_id="KETTLE-01", rule_version=ver, active_count=12,
        padding_ignored=0, choked_ignored=0, hemihydrate_pct=Decimal(overall_p),
        anhydrite_pct=Decimal(overall_a), purity_std_pct=Decimal("0.15"),
        total_feed_tph=sum((b.total_feed_tph for b in breakdowns), Decimal("0")),
        canonical_digest=f"canon-{lot}-{ver}", chamber_breakdowns=breakdowns,
    )


class TestPhaseWarden(unittest.TestCase):
    def setUp(self) -> None:
        self.reg = KilnRegistryService(":memory:")
        self.reg.register_rule_version(
            KilnRuleVersion("v1", "KETTLE-01", drift_limit_pct=1.8, anhydrite_cap_pct=3.5), activate=True
        )
        self.sched = SteamSchedulerService(self.reg, ScheduleConfig(target_accum_steps=3))
        self.warden = PhaseWardenService(self.reg, self.sched)

    def tearDown(self) -> None:
        self.reg.close()

    def test_clean_lot_passes_drift_gate_and_persists_commit(self) -> None:
        brks = (
            ChamberPurityBreakdown("CH-A1", 6, Decimal("94.40"), Decimal("1.30"), Decimal("20.0")),
            ChamberPurityBreakdown("CH-B2", 6, Decimal("94.20"), Decimal("1.40"), Decimal("20.0")),
        )
        ev = self.warden.evaluate_and_commit_lot(_lot_report("LOT-CLEAN", brks, "94.30", "1.35"))
        self.assertTrue(ev.passed)
        self.assertEqual(ev.action, "ACCEPT")
        self.assertTrue(ev.commit_created)
        self.assertEqual(ev.quarantined_chambers, ())

    def test_severe_overburn_chamber_is_quarantined_with_zero_weight(self) -> None:
        brks = (
            ChamberPurityBreakdown("CH-A1", 6, Decimal("94.50"), Decimal("1.20"), Decimal("20.0")),
            ChamberPurityBreakdown("CH-D4", 6, Decimal("86.00"), Decimal("6.80"), Decimal("20.0")),
        )
        ev = self.warden.evaluate_and_commit_lot(_lot_report("LOT-OVER", brks, "90.25", "4.00"))
        self.assertTrue(ev.passed)
        self.assertEqual(ev.action, "DOWNWEIGHT_QUARANTINE")
        self.assertEqual(ev.quarantined_chambers, ("CH-D4",))
        self.assertEqual(ev.chamber_weights["CH-D4"], Decimal("0"))
        self.assertEqual(ev.effective_purity_pct, Decimal("94.5000000000"))
        self.assertEqual(len(self.reg.list_quarantines("KETTLE-01", "LOT-OVER")), 1)

    def test_excessive_purity_drift_is_rejected_without_commit(self) -> None:
        brks = (
            ChamberPurityBreakdown("CH-A1", 6, Decimal("89.50"), Decimal("2.10"), Decimal("20.0")),
        )
        ev = self.warden.evaluate_and_commit_lot(_lot_report("LOT-DRIFT", brks, "89.50", "2.10"))
        self.assertFalse(ev.passed)
        self.assertEqual(ev.action, "REJECT_DRIFT")
        self.assertFalse(ev.commit_created)
        self.assertEqual(len(self.reg.list_active_commits("KETTLE-01")), 0)

    def test_late_lot_retraction_restores_checkpoint_ema_from_clean_commits(self) -> None:
        b1 = (ChamberPurityBreakdown("CH-A1", 6, Decimal("94.80"), Decimal("1.10"), Decimal("20.0")),)
        b2 = (ChamberPurityBreakdown("CH-A1", 6, Decimal("92.60"), Decimal("2.20"), Decimal("20.0")),)
        self.warden.evaluate_and_commit_lot(_lot_report("LOT-01", b1, "94.80", "1.10"))
        self.warden.evaluate_and_commit_lot(_lot_report("LOT-02", b2, "92.60", "2.20"))

        outcome = self.warden.retract_late_lot("KETTLE-01", "LOT-02")
        self.assertEqual(outcome.status, "RETRACTED")
        self.assertEqual(outcome.remaining_active_lots, 1)
        self.assertEqual(outcome.restored_purity_ema, Decimal("94.800000"))

        with self.assertRaises(PhaseWardenError):
            self.warden.retract_late_lot("KETTLE-01", "LOT-02")

    def test_version_rollback_flushes_dirty_accumulator_and_restores_prior_rule(self) -> None:
        self.reg.register_rule_version(KilnRuleVersion("v2", "KETTLE-01", base_steam_bar=4.6), activate=True)
        b_v2 = (ChamberPurityBreakdown("CH-A1", 4, Decimal("94.10"), Decimal("1.30"), Decimal("10.0")),)
        self.sched.accumulate_microbatch(_lot_report("LOT-V2-PART", b_v2, "94.10", "1.30", ver="v2"))

        rb = self.warden.rollback_and_isolate("KETTLE-01", "v1")
        self.assertEqual(rb.previous_version_id, "v2")
        self.assertEqual(rb.active_version_id, "v1")
        self.assertEqual(rb.flushed_dirty_steps, 1)
        self.assertIsNone(self.sched.get_accumulator("KETTLE-01"))

    def test_stale_version_report_is_blocked_at_warden_gate(self) -> None:
        self.reg.register_rule_version(KilnRuleVersion("v2", "KETTLE-01"), activate=True)
        brks = (ChamberPurityBreakdown("CH-A1", 4, Decimal("94.20"), Decimal("1.20"), Decimal("10.0")),)
        with self.assertRaises(StaleVersionRejectedError):
            self.warden.evaluate_and_commit_lot(_lot_report("LOT-OLD", brks, "94.20", "1.20", ver="v1"))


if __name__ == "__main__":
    unittest.main()
