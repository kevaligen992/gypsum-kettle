"""Independent unit tests for hydrate_norm scaling, zero-contribution masking, and guards."""

from __future__ import annotations

from decimal import Decimal
import math
import unittest

from gypsum_kettle.hydrate_norm import (
    CalibrationScale,
    CalibrationVersionError,
    HydrateNormService,
)
from gypsum_kettle.kiln_registry.contracts import KilnRuleVersion
from gypsum_kettle.stucco_feeder import KettleProbeReading, StuccoFeederService


def _reading(seq: int, temp: float = 155.0, air: float = 22.0, water: float = 6.21, anh: float = 1.2, feed: float = 12.0, ver: str = "v1") -> KettleProbeReading:
    return KettleProbeReading(
        seq, "LOT-N1", "KETTLE-01", "CH-A1", 1000 + seq, temp, air, water, feed, 4.2, anh, False, False, ver,
    )


class TestHydrateNorm(unittest.TestCase):
    def setUp(self) -> None:
        self.feeder = StuccoFeederService()
        self.norm = HydrateNormService()
        self.rule = KilnRuleVersion("v1", "KETTLE-01", target_temp_c=155.0, temp_span_c=6.0)
        self.scale = self.norm.build_scale_from_rule(self.rule)

    def test_padding_and_choked_slots_produce_strict_zero_contribution(self) -> None:
        readings = [_reading(1, temp=155.0), _reading(2, temp=-999.0), _reading(3, temp=156.0)]
        shard = self.feeder.build_microbatch_shards(readings, batch_size=6, pad_to_batch_size=True)[0]
        aligned = self.norm.align_shard(shard, self.scale)

        self.assertEqual(aligned.active_count, 2)
        self.assertEqual(aligned.choked_count, 1)
        self.assertEqual(aligned.padding_count, 3)
        for sample in aligned.samples:
            if not sample.active:
                self.assertEqual(sample.feed_weight, Decimal("0"))
                self.assertEqual(sample.hemihydrate_est_pct, Decimal("0"))
                self.assertEqual(sample.anhydrite_pct, Decimal("0"))

    def test_zero_variance_flat_sensor_series_produces_finite_safe_scale(self) -> None:
        readings = [_reading(i, temp=155.0, air=22.0, water=6.21) for i in range(1, 7)]
        shards = self.feeder.build_microbatch_shards(readings, batch_size=6)
        fitted = self.norm.fit_reference_scale(shards, version_id="v1")
        self.assertGreater(fitted.temp_scale_c, 0.0)
        aligned = self.norm.align_shard(shards[0], fitted)
        for sample in aligned.samples:
            self.assertTrue(math.isfinite(sample.norm_temp_delta))
            self.assertEqual(sample.norm_temp_delta, 0.0)
            self.assertGreater(sample.hemihydrate_est_pct, Decimal("90"))

    def test_extreme_sensor_spike_is_clamped_without_overflow(self) -> None:
        readings = [_reading(1, temp=9500.0, air=800.0, water=18.0, anh=2.0)]
        shard = self.feeder.build_microbatch_shards(readings, batch_size=1)[0]
        aligned = self.norm.align_shard(shard, self.scale)
        sample = aligned.samples[0]
        self.assertEqual(sample.norm_temp_delta, self.scale.clamp_sigma)
        self.assertEqual(sample.norm_airflow_delta, self.scale.clamp_sigma)
        self.assertGreaterEqual(sample.hemihydrate_est_pct, Decimal("0"))
        self.assertLessEqual(sample.hemihydrate_est_pct, Decimal("100"))

    def test_rule_version_mismatch_raises_calibration_error(self) -> None:
        shard = self.feeder.build_microbatch_shards([_reading(1, ver="v2")], batch_size=1)[0]
        with self.assertRaises(CalibrationVersionError):
            self.norm.align_shard(shard, self.scale)

    def test_sample_purity_invariant_to_batch_size_and_peer_samples(self) -> None:
        target = _reading(1, temp=156.4, air=23.1, water=6.12, anh=1.45)
        peer = _reading(2, temp=168.0, air=18.5, water=5.70, anh=4.20)
        solo_shard = self.feeder.build_microbatch_shards([target], batch_size=1)[0]
        pair_shard = self.feeder.build_microbatch_shards([target, peer], batch_size=4, pad_to_batch_size=True)[0]

        solo_sample = self.norm.align_shard(solo_shard, self.scale).samples[0]
        pair_sample = self.norm.align_shard(pair_shard, self.scale).samples[0]
        self.assertEqual(solo_sample.hemihydrate_est_pct, pair_sample.hemihydrate_est_pct)
        self.assertEqual(solo_sample.feed_weight, pair_sample.feed_weight)

    def test_mask_coverage_summary_and_degenerate_scale_floor(self) -> None:
        zero_scale = CalibrationScale("v1", temp_scale_c=0.0, airflow_scale_kpa=0.0, water_scale_pct=0.0)
        readings = [_reading(1, temp=157.0), _reading(2, temp=-999.0)]
        shards = self.feeder.build_microbatch_shards(readings, batch_size=4, pad_to_batch_size=True)
        aligned = self.norm.align_shards(shards, zero_scale)
        summary = self.norm.summarize_mask_coverage(aligned)
        self.assertEqual(summary["active_slots"], 1)
        self.assertEqual(summary["choked_slots"], 1)
        self.assertEqual(summary["padding_slots"], 2)
        self.assertEqual(aligned[0].samples[0].norm_temp_delta, 0.0)


if __name__ == "__main__":
    unittest.main()
