"""Independent unit tests for stucco_feeder window slicing, padding masks, and sharding."""

from __future__ import annotations

import math
import unittest

from gypsum_kettle.stucco_feeder import (
    FeederWindowError,
    KettleProbeReading,
    StuccoFeederService,
)


def _probe(seq: int, ts_ms: int, chamber: str = "CH-A1", temp: float = 155.0, airflow: float = 22.0, water: float = 6.21, feed: float = 12.0) -> KettleProbeReading:
    return KettleProbeReading(
        probe_seq=seq, calcine_lot="LOT-100", kettle_id="KETTLE-01", chamber_id=chamber,
        event_ts_ms=ts_ms, bed_temp_c=temp, airflow_kpa=airflow, crystal_water_pct=water,
        feed_tph=feed, steam_bar=4.2, anhydrite_pct=1.2, rule_version="v1",
    )


class TestStuccoFeeder(unittest.TestCase):
    def setUp(self) -> None:
        self.feeder = StuccoFeederService()

    def test_half_open_window_boundary_excludes_exact_end_cutoff(self) -> None:
        readings = [_probe(1, 999), _probe(2, 1000), _probe(3, 1500), _probe(4, 2000), _probe(5, 2001)]
        sliced = self.feeder.slice_window(readings, window_start_ms=1000, window_end_ms=2000)
        self.assertEqual([r.probe_seq for r in sliced.before_window], [1])
        self.assertEqual([r.probe_seq for r in sliced.in_window], [2, 3])
        self.assertEqual([r.probe_seq for r in sliced.after_or_at_cutoff], [4, 5])

        next_sliced = self.feeder.slice_window(readings, window_start_ms=2000, window_end_ms=3000)
        self.assertEqual([r.probe_seq for r in next_sliced.in_window], [4, 5])

    def test_invalid_window_or_batch_size_raises_error(self) -> None:
        with self.assertRaises(FeederWindowError):
            self.feeder.slice_window([], window_start_ms=2000, window_end_ms=2000)
        with self.assertRaises(FeederWindowError):
            self.feeder.build_microbatch_shards([_probe(1, 1000)], batch_size=0)

    def test_microbatch_padding_sets_explicit_false_mask(self) -> None:
        readings = [_probe(i, 1000 + i) for i in range(1, 6)]
        shards = self.feeder.build_microbatch_shards(readings, batch_size=4, pad_to_batch_size=True)
        self.assertEqual(len(shards), 2)
        self.assertEqual(shards[0].active_slots, 4)
        self.assertEqual(shards[0].padded_slots, 0)
        self.assertEqual(shards[1].active_slots, 1)
        self.assertEqual(shards[1].padded_slots, 3)
        self.assertEqual(shards[1].valid_mask, (True, False, False, False))
        self.assertTrue(all(r.is_padding for r in shards[1].readings[1:]))

    def test_choked_chute_sentinel_and_nan_masked_inactive(self) -> None:
        readings = [
            _probe(1, 1000, temp=155.0),
            _probe(2, 1001, temp=-999.0),
            _probe(3, 1002, airflow=math.nan),
            _probe(4, 1003, feed=0.0),
        ]
        shards = self.feeder.build_microbatch_shards(readings, batch_size=4)
        self.assertEqual(shards[0].active_slots, 1)
        self.assertEqual(shards[0].choked_slots, 3)
        self.assertEqual(shards[0].valid_mask, (True, False, False, False))

    def test_chamber_sharding_orders_chambers_deterministically_with_padding(self) -> None:
        readings = [
            _probe(1, 1000, chamber="CH-C3"),
            _probe(2, 1001, chamber="CH-A1"),
            _probe(3, 1002, chamber="CH-B2"),
            _probe(4, 1003, chamber="CH-A1"),
        ]
        shards = self.feeder.build_chamber_shards(readings, pad_width=4)
        self.assertEqual([s.shard_id for s in shards], ["CHAMBER-CH-A1", "CHAMBER-CH-B2", "CHAMBER-CH-C3"])
        self.assertEqual(shards[0].active_slots, 2)
        self.assertEqual(shards[0].padded_slots, 2)
        self.assertEqual(shards[1].active_slots, 1)
        self.assertEqual(shards[1].padded_slots, 3)

    def test_parse_raw_payload_converts_json_dictionaries(self) -> None:
        raw = [
            {"probe_seq": 7, "chamber_id": "CH-B2", "bed_temp_c": 156.2, "feed_tph": 14.5},
            {"probe_seq": 8, "chamber_id": "CH-A1", "bed_temp_c": -999.0},
        ]
        parsed = self.feeder.parse_raw_payload(raw, default_version="v2")
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[0].rule_version, "v2")
        self.assertEqual(parsed[0].canonical_key(), "KETTLE-01:CH-B2:00000007")
        shards = self.feeder.build_microbatch_shards(parsed, batch_size=2)
        self.assertEqual(shards[0].active_slots, 1)
        self.assertEqual(shards[0].choked_slots, 1)


if __name__ == "__main__":
    unittest.main()
