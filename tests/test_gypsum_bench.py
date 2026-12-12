"""Independent unit tests for gypsum_bench 5-mode equivalence, audit, and O(N) benchmark."""

from __future__ import annotations

import unittest

from gypsum_kettle.gypsum_bench import GypsumBenchService
from gypsum_kettle.kiln_registry import KilnRegistryService, KilnRuleVersion


class TestGypsumBench(unittest.TestCase):
    def setUp(self) -> None:
        self.bench = GypsumBenchService()

    def test_dataset_generator_is_deterministic_and_injects_overburn_and_choked(self) -> None:
        a = self.bench.generate_sample_readings(count=36, seed=1707)
        b = self.bench.generate_sample_readings(count=36, seed=1707)
        self.assertEqual(a, b)
        self.assertTrue(any(r.is_choked for r in a))
        self.assertTrue(any(r.anhydrite_pct > 5.0 for r in a))

    def test_five_mode_replay_passes_with_zero_drift_and_version_isolation(self) -> None:
        readings = self.bench.generate_sample_readings(count=32, include_overburn=True, include_choked=True)
        replay = self.bench.run_five_mode_replay(readings)
        self.assertTrue(replay.passed)
        self.assertTrue(replay.digests_identical)
        self.assertTrue(replay.version_swap_isolated)
        self.assertEqual(replay.max_purity_drift, 0.0)
        self.assertEqual(replay.max_anhydrite_drift, 0.0)
        self.assertEqual(replay.max_std_drift, 0.0)
        self.assertEqual(set(replay.modes.keys()), {"single", "microbatch", "full_batch", "shuffled", "padded_multishard"})

    def test_reconcile_audit_quarantines_overburn_chamber_and_improves_purity(self) -> None:
        readings = self.bench.generate_sample_readings(count=36, include_overburn=True, include_choked=True)
        audit = self.bench.run_reconcile_audit(readings, batch_size=8)
        self.assertTrue(audit.aligned)
        self.assertEqual(audit.warden_action, "DOWNWEIGHT_QUARANTINE")
        self.assertIn("CH-D4", audit.quarantined_chambers)
        self.assertGreater(audit.post_quarantine_purity_pct, audit.pre_quarantine_purity_pct)
        self.assertGreater(audit.choked_ignored, 0)
        self.assertGreater(audit.padding_ignored, 0)

    def test_reconcile_audit_reuses_caller_registry_and_advances_revision(self) -> None:
        reg = KilnRegistryService(":memory:")
        try:
            reg.register_rule_version(KilnRuleVersion("v1", "KETTLE-01"), activate=True)
            r1 = self.bench.generate_sample_readings(count=16, calcine_lot="LOT-A", include_overburn=False)
            r2 = self.bench.generate_sample_readings(count=16, calcine_lot="LOT-B", include_overburn=False, seed=2026)
            a1 = self.bench.run_reconcile_audit(r1, registry=reg)
            a2 = self.bench.run_reconcile_audit(r2, registry=reg)
            self.assertEqual(a1.warden_action, "ACCEPT")
            self.assertGreater(a2.checkpoint_revision, a1.checkpoint_revision)
        finally:
            reg.close()

    def test_linear_benchmark_reports_throughput_p95_memory_and_linear_scaling(self) -> None:
        report = self.bench.run_linear_benchmark(items=400, batch_size=32)
        self.assertEqual(report.items, 400)
        self.assertGreater(report.throughput_items_per_sec, 0.0)
        self.assertGreaterEqual(report.p95_batch_latency_ms, 0.0)
        self.assertGreater(report.peak_memory_kb, 0.0)
        self.assertTrue(report.linear_ok)

    def test_audit_digest_reproducible_across_identical_runs(self) -> None:
        readings = self.bench.generate_sample_readings(count=20, seed=77)
        first = self.bench.run_reconcile_audit(readings)
        second = self.bench.run_reconcile_audit(readings)
        self.assertEqual(first.reconcile_digest, second.reconcile_digest)
        self.assertEqual(first.post_quarantine_purity_pct, second.post_quarantine_purity_pct)


if __name__ == "__main__":
    unittest.main()
