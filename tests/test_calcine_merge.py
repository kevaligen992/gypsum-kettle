"""Independent unit tests for calcine_merge deterministic 5-mode reduction and variance."""

from __future__ import annotations

from decimal import Decimal
import random
import unittest

from gypsum_kettle.calcine_merge import (
    CalcineMergeService,
    MergeCompatibilityError,
    VersionMismatchError,
)
from gypsum_kettle.hydrate_norm import HydrateNormService
from gypsum_kettle.kiln_registry.contracts import KilnRuleVersion
from gypsum_kettle.stucco_feeder import KettleProbeReading, StuccoFeederService


def _make_dataset(count: int = 24, version: str = "v1") -> list[KettleProbeReading]:
    rng = random.Random(42)
    chambers = ("CH-A1", "CH-B2", "CH-C3")
    items: list[KettleProbeReading] = []
    for idx in range(count):
        items.append(
            KettleProbeReading(
                probe_seq=idx + 1, calcine_lot="LOT-MERGE", kettle_id="KETTLE-01",
                chamber_id=chambers[idx % 3], event_ts_ms=10000 + idx * 100,
                bed_temp_c=153.5 + rng.uniform(0.0, 4.0), airflow_kpa=21.0 + rng.uniform(0.0, 2.5),
                crystal_water_pct=6.10 + rng.uniform(0.0, 0.25), feed_tph=10.0 + rng.uniform(0.0, 6.0),
                steam_bar=4.2, anhydrite_pct=1.0 + rng.uniform(0.0, 1.2), rule_version=version,
            )
        )
    return items


class TestCalcineMerge(unittest.TestCase):
    def setUp(self) -> None:
        self.feeder = StuccoFeederService()
        self.norm = HydrateNormService()
        self.merger = CalcineMergeService(self.norm)
        self.scale = self.norm.build_scale_from_rule(KilnRuleVersion("v1", "KETTLE-01"))

    def test_five_execution_modes_are_bit_for_bit_identical(self) -> None:
        data = _make_dataset(23)
        shuffled = list(data)
        random.Random(99).shuffle(shuffled)

        single = self.merger.align_and_reduce_shards(self.feeder.build_microbatch_shards(data, 1), self.scale)
        micro = self.merger.align_and_reduce_shards(self.feeder.build_microbatch_shards(data, 4, pad_to_batch_size=True), self.scale)
        full = self.merger.align_and_reduce_shards(self.feeder.build_microbatch_shards(data, 23), self.scale)
        shuf = self.merger.align_and_reduce_shards(self.feeder.build_microbatch_shards(shuffled, 5), self.scale)
        padded = self.merger.align_and_reduce_shards(self.feeder.build_chamber_shards(data, pad_width=12), self.scale)

        for candidate in (single, micro, shuf, padded):
            self.assertEqual(candidate.hemihydrate_pct, full.hemihydrate_pct)
            self.assertEqual(candidate.anhydrite_pct, full.anhydrite_pct)
            self.assertEqual(candidate.purity_std_pct, full.purity_std_pct)
            self.assertEqual(candidate.total_feed_tph, full.total_feed_tph)
            self.assertEqual(candidate.canonical_digest, full.canonical_digest)

    def test_shifted_variance_preserves_precision_on_high_baseline_low_spread(self) -> None:
        tight = [
            KettleProbeReading(1, "LOT-S", "KETTLE-01", "CH-A1", 1000, 155.0, 22.0, 6.2100, 10.0, 4.2, 1.000001, rule_version="v1"),
            KettleProbeReading(2, "LOT-S", "KETTLE-01", "CH-A1", 1001, 155.0, 22.0, 6.2100, 10.0, 4.2, 1.000003, rule_version="v1"),
        ]
        rep = self.merger.align_and_reduce_shards(self.feeder.build_microbatch_shards(tight, 2), self.scale)
        self.assertEqual(rep.purity_std_pct, Decimal("0.0000010000"))

    def test_constant_readings_produce_exact_zero_std(self) -> None:
        const = [
            KettleProbeReading(i, "LOT-Z", "KETTLE-01", "CH-A1", 1000 + i, 155.0, 22.0, 6.21, 12.0, 4.2, 1.2, rule_version="v1")
            for i in range(1, 6)
        ]
        rep = self.merger.align_and_reduce_shards(self.feeder.build_microbatch_shards(const, 2, pad_to_batch_size=True), self.scale)
        self.assertEqual(rep.purity_std_pct, Decimal("0.0000000000"))

    def test_cross_version_partial_merge_raises_version_mismatch(self) -> None:
        b1 = self.norm.align_shard(self.feeder.build_microbatch_shards(_make_dataset(3, "v1"), 3)[0], self.scale)
        scale_v2 = self.norm.build_scale_from_rule(KilnRuleVersion("v2", "KETTLE-01"))
        b2 = self.norm.align_shard(self.feeder.build_microbatch_shards(_make_dataset(3, "v2"), 3)[0], scale_v2)
        p1 = self.merger.reduce_batch(b1)
        p2 = self.merger.reduce_batch(b2)
        with self.assertRaises(VersionMismatchError):
            self.merger.merge_partials([p1, p2])

    def test_chamber_downweighting_excludes_zero_weighted_overburn_chamber(self) -> None:
        data = _make_dataset(6)
        shards = self.feeder.build_chamber_shards(data)
        full = self.merger.align_and_reduce_shards(shards, self.scale)
        filtered = self.merger.align_and_reduce_shards(
            shards, self.scale, chamber_weights={"CH-A1": Decimal("1"), "CH-B2": Decimal("1"), "CH-C3": Decimal("0")}
        )
        self.assertEqual(filtered.active_count, full.active_count - 2)
        self.assertLess(filtered.total_feed_tph, full.total_feed_tph)

    def test_empty_input_and_all_choked_batch_handled_cleanly(self) -> None:
        with self.assertRaises(MergeCompatibilityError):
            self.merger.merge_partials([])
        choked = [KettleProbeReading(1, "LOT-C", "KETTLE-01", "CH-A1", 1000, -999.0, -999.0, -1.0, 0.0, 4.2, 0.0, rule_version="v1")]
        rep = self.merger.align_and_reduce_shards(self.feeder.build_microbatch_shards(choked, 2, pad_to_batch_size=True), self.scale)
        self.assertEqual(rep.active_count, 0)
        self.assertEqual(rep.hemihydrate_pct, Decimal("0.0000000000"))
        self.assertEqual(rep.choked_ignored, 1)
        self.assertEqual(rep.padding_ignored, 1)


if __name__ == "__main__":
    unittest.main()
