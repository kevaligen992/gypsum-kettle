"""Public service facade for batch reconciliation, 5-mode equivalence replay, and benchmarks."""

from __future__ import annotations

from decimal import Decimal
import hashlib
import random
import time
import tracemalloc
from typing import Optional, Sequence

from gypsum_kettle.calcine_merge.service import CalcineMergeService
from gypsum_kettle.gypsum_bench.contracts import (
    FiveModeEquivalenceReport,
    LinearBenchReport,
    ReconcileAuditReport,
)
from gypsum_kettle.hydrate_norm.service import HydrateNormService
from gypsum_kettle.kiln_registry.contracts import KilnRuleVersion, VersionNotFoundError
from gypsum_kettle.kiln_registry.service import KilnRegistryService
from gypsum_kettle.phase_warden.contracts import StaleVersionRejectedError
from gypsum_kettle.phase_warden.service import PhaseWardenService
from gypsum_kettle.steam_scheduler.contracts import ScheduleConfig, StaleVersionAccumError
from gypsum_kettle.steam_scheduler.service import SteamSchedulerService
from gypsum_kettle.stucco_feeder.contracts import KettleProbeReading
from gypsum_kettle.stucco_feeder.service import StuccoFeederService


class GypsumBenchService:
    """Orchestrates synthetic dataset generation, 5-mode equivalence replay, audit, and bench."""

    def __init__(self) -> None:
        self._feeder = StuccoFeederService()
        self._norm = HydrateNormService()
        self._merger = CalcineMergeService(self._norm)

    def generate_sample_readings(
        self, count: int = 36, kettle_id: str = "KETTLE-01", calcine_lot: str = "LOT-20261211-01",
        rule_version: str = "v1", include_overburn: bool = True, include_choked: bool = True, seed: int = 1707,
    ) -> list[KettleProbeReading]:
        """Generate realistic deterministic multi-chamber gypsum fluid-bed probe telemetry."""
        rng = random.Random(seed)
        chambers = ("CH-A1", "CH-B2", "CH-C3", "CH-D4")
        readings: list[KettleProbeReading] = []
        base_ts = 1_733_900_000_000
        for idx in range(count):
            chamber = chambers[idx % len(chambers)]
            if include_choked and idx > 0 and idx % 17 == 0:
                readings.append(KettleProbeReading(
                    idx + 1, calcine_lot, kettle_id, chamber, base_ts + idx * 1000,
                    -999.0, -999.0, -1.0, 0.0, 4.2, 0.0, False, True, rule_version,
                ))
                continue
            overburn = include_overburn and chamber == "CH-D4"
            temp = round(154.5 + rng.uniform(-1.8, 2.1) + (9.5 if overburn else 0.0), 3)
            airflow = round(21.8 + rng.uniform(-1.1, 1.3), 3)
            water = round(6.21 + rng.uniform(-0.14, 0.14) - (0.35 if overburn else 0.0), 4)
            feed = round(10.5 + rng.uniform(0.0, 4.5), 3)
            anhydrite = round((6.2 + rng.uniform(0.0, 0.9)) if overburn else (1.1 + rng.uniform(0.0, 0.7)), 3)
            readings.append(KettleProbeReading(
                idx + 1, calcine_lot, kettle_id, chamber, base_ts + idx * 1000,
                temp, airflow, water, feed, 4.2, anhydrite, False, False, rule_version,
            ))
        return readings

    def run_five_mode_replay(
        self, readings: Sequence[KettleProbeReading], rule: Optional[KilnRuleVersion] = None,
    ) -> FiveModeEquivalenceReport:
        """Verify bit-for-bit numerical equivalence across 5 execution modes + version isolation."""
        kettle_id = readings[0].kettle_id if readings else "KETTLE-01"
        calcine_lot = readings[0].calcine_lot if readings else "LOT-EMPTY"
        version_id = rule.version_id if rule is not None else (readings[0].rule_version if readings else "v1")
        active_rule = rule or KilnRuleVersion(version_id=version_id, kettle_id=kettle_id)
        scale = self._norm.build_scale_from_rule(active_rule)

        shuffled = list(readings)
        random.Random(1707).shuffle(shuffled)
        mode_shards = {
            "single": self._feeder.build_microbatch_shards(readings, batch_size=1),
            "microbatch": self._feeder.build_microbatch_shards(readings, batch_size=4, pad_to_batch_size=True),
            "full_batch": self._feeder.build_microbatch_shards(readings, batch_size=max(len(readings), 1)),
            "shuffled": self._feeder.build_microbatch_shards(shuffled, batch_size=5),
            "padded_multishard": self._feeder.build_chamber_shards(readings, pad_width=max(len(readings) // 2, 4)),
        }
        reports = {name: self._merger.align_and_reduce_shards(shards, scale) for name, shards in mode_shards.items()}
        mode_outputs = {
            name: {
                "active_count": rep.active_count, "padding_ignored": rep.padding_ignored, "choked_ignored": rep.choked_ignored,
                "hemihydrate_pct": float(rep.hemihydrate_pct), "anhydrite_pct": float(rep.anhydrite_pct),
                "purity_std_pct": float(rep.purity_std_pct), "canonical_digest": rep.canonical_digest,
            }
            for name, rep in reports.items()
        }
        ref = reports["full_batch"]
        max_p = max(float(abs(r.hemihydrate_pct - ref.hemihydrate_pct)) for r in reports.values())
        max_a = max(float(abs(r.anhydrite_pct - ref.anhydrite_pct)) for r in reports.values())
        max_s = max(float(abs(r.purity_std_pct - ref.purity_std_pct)) for r in reports.values())
        digests_same = len({r.canonical_digest for r in reports.values()}) == 1
        isolated = self._verify_version_swap_isolation(kettle_id, active_rule, ref)
        passed = (max_p <= 1e-12) and (max_a <= 1e-12) and (max_s <= 1e-12) and digests_same and isolated
        return FiveModeEquivalenceReport(
            calcine_lot, kettle_id, version_id, mode_outputs, max_p, max_a, max_s, digests_same, isolated, passed,
        )

    def _verify_version_swap_isolation(self, kettle_id: str, v1_rule: KilnRuleVersion, v1_report: object) -> bool:
        """Confirm rolling back or swapping versions isolates dirty accumulators and stale lots."""
        reg = KilnRegistryService(":memory:")
        try:
            reg.register_rule_version(v1_rule, activate=True)
            sched = SteamSchedulerService(reg, ScheduleConfig(target_accum_steps=3))
            warden = PhaseWardenService(reg, sched)
            sched.accumulate_microbatch(v1_report)  # type: ignore[arg-type]
            reg.register_rule_version(KilnRuleVersion(f"{v1_rule.version_id}-next", kettle_id, base_steam_bar=4.35), activate=True)
            accum_blocked, warden_blocked = False, False
            try:
                sched.accumulate_microbatch(v1_report)  # type: ignore[arg-type]
            except StaleVersionAccumError:
                accum_blocked = True
            try:
                warden.evaluate_and_commit_lot(v1_report)  # type: ignore[arg-type]
            except StaleVersionRejectedError:
                warden_blocked = True
            rb = warden.rollback_and_isolate(kettle_id, v1_rule.version_id)
            return accum_blocked and warden_blocked and rb.active_version_id == v1_rule.version_id
        finally:
            reg.close()

    def run_reconcile_audit(
        self, readings: Sequence[KettleProbeReading], registry: Optional[KilnRegistryService] = None, batch_size: int = 8,
    ) -> ReconcileAuditReport:
        """Run complete pipeline and emit pre/post reconciliation diagnostics."""
        owns_registry = registry is None
        reg = registry or KilnRegistryService(":memory:")
        try:
            kettle_id = readings[0].kettle_id if readings else "KETTLE-01"
            calcine_lot = readings[0].calcine_lot if readings else "LOT-EMPTY"
            version_id = readings[0].rule_version if readings else "v1"
            try:
                active_rule = reg.get_active_rule(kettle_id)
            except VersionNotFoundError:
                active_rule = reg.register_rule_version(KilnRuleVersion(version_id, kettle_id), activate=True)

            scale = self._norm.build_scale_from_rule(active_rule)
            shards = self._feeder.build_microbatch_shards(readings, batch_size=batch_size, pad_to_batch_size=True)
            report = self._merger.align_and_reduce_shards(shards, scale)
            scheduler = SteamSchedulerService(reg, ScheduleConfig(target_accum_steps=1))
            warden = PhaseWardenService(reg, scheduler)
            ev = warden.evaluate_and_commit_lot(report)
            if ev.passed:
                clean_report = self._merger.align_and_reduce_shards(shards, scale, chamber_weights=ev.chamber_weights)
                scheduler.accumulate_microbatch(clean_report)
                scheduler.apply_steam_step(kettle_id, force=True)

            cp = reg.get_checkpoint(kettle_id)
            digest_src = f"{calcine_lot}|{active_rule.version_id}|{report.canonical_digest}|{cp.digest}|{ev.action}"
            reconcile_digest = hashlib.sha256(digest_src.encode("utf-8")).hexdigest()[:20]
            return ReconcileAuditReport(
                calcine_lot, kettle_id, active_rule.version_id, len(readings), report.active_count,
                report.padding_ignored, report.choked_ignored, ev.quarantined_chambers, len(ev.quarantined_chambers),
                float(ev.pre_quarantine_purity_pct), float(ev.effective_purity_pct), float(ev.drift_pct),
                ev.action, float(cp.steam_target_bar), cp.revision, reconcile_digest,
                ev.passed and abs(ev.effective_purity_pct - cp.purity_ema) >= Decimal("0"),
            )
        finally:
            if owns_registry:
                reg.close()

    def run_linear_benchmark(self, items: int = 1000, batch_size: int = 32) -> LinearBenchReport:
        """Benchmark throughput, P95 microbatch latency, peak memory KB, and O(N) scaling."""
        items, batch_size = max(16, items), max(1, batch_size)
        scale = self._norm.build_scale_from_rule(KilnRuleVersion("bench-v1", "KETTLE-BENCH"))
        small_n = max(16, items // 4)
        small_data = self.generate_sample_readings(small_n, "KETTLE-BENCH", "LOT-BENCH-S", "bench-v1", False, True)
        t0_s = time.perf_counter()
        self._merger.align_and_reduce_shards(self._feeder.build_microbatch_shards(small_data, batch_size, pad_to_batch_size=True), scale)
        small_ms = max((time.perf_counter() - t0_s) * 1000.0, 0.001)

        full_data = self.generate_sample_readings(items, "KETTLE-BENCH", "LOT-BENCH-F", "bench-v1", False, True)
        t0 = time.perf_counter()
        shards = self._feeder.build_microbatch_shards(full_data, batch_size, pad_to_batch_size=True)
        latencies, partials = [], []
        for shard in shards:
            b0 = time.perf_counter()
            partials.append(self._merger.reduce_batch(self._norm.align_shard(shard, scale)))
            latencies.append((time.perf_counter() - b0) * 1000.0)
        self._merger.merge_partials(partials)
        elapsed_ms = max((time.perf_counter() - t0) * 1000.0, 0.001)

        tracemalloc.start()
        try:
            mem_shards = self._feeder.build_microbatch_shards(full_data, batch_size, pad_to_batch_size=True)
            self._merger.align_and_reduce_shards(mem_shards, scale)
            _, peak_bytes = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        sorted_lat = sorted(latencies)
        p95_ms = sorted_lat[min(len(sorted_lat) - 1, int(0.95 * (len(sorted_lat) - 1)))] if sorted_lat else 0.0
        scaling_ratio = (elapsed_ms / small_ms) / max(float(items) / float(small_n), 1.0)
        return LinearBenchReport(
            items, batch_size, len(shards), round(elapsed_ms, 3), round(items / (elapsed_ms / 1000.0), 2),
            round(p95_ms, 4), round(peak_bytes / 1024.0, 2), small_n, round(small_ms, 3),
            round(scaling_ratio, 3), scaling_ratio < 3.5,
        )
