"""Tests for lot-boundary integrity, steam-setting alignment, and per-kettle lot isolation.

Covers the requirements that:
* per-chamber shard reporting and whole-lot direct reporting yield identical purity and the
  feed-weighted steam setting, including under choked/disordered arrival;
* partial aggregates carrying different calcine lots (same kettle or same lot name across
  kettles) are never silently merged;
* each kettle keeps an independent pressure-adjustment ledger even for same-named lots.
"""

from __future__ import annotations

from decimal import Decimal
import random
import unittest

from gypsum_kettle.calcine_merge import (
    CalcineMergeService,
    LotMismatchError,
    MergeCompatibilityError,
)
from gypsum_kettle.hydrate_norm import HydrateNormService
from gypsum_kettle.kiln_registry import KilnRegistryService, KilnRuleVersion
from gypsum_kettle.steam_scheduler import ScheduleConfig, SteamSchedulerService
from gypsum_kettle.stucco_feeder import KettleProbeReading, StuccoFeederService


def _probe(seq: int, lot: str, kettle: str, chamber: str, steam: float = 4.2, choked: bool = False, ver: str = "v1") -> KettleProbeReading:
    rng = random.Random(1000 + seq)
    if choked:
        return KettleProbeReading(
            seq, lot, kettle, chamber, 10_000 + seq * 100,
            -999.0, -999.0, -1.0, 0.0, steam, 0.0, False, True, ver,
        )
    return KettleProbeReading(
        seq, lot, kettle, chamber, 10_000 + seq * 100,
        round(153.5 + rng.uniform(0.0, 4.0), 3), round(21.0 + rng.uniform(0.0, 2.5), 3),
        round(6.10 + rng.uniform(0.0, 0.25), 4), round(10.0 + rng.uniform(0.0, 6.0), 3),
        steam, round(1.0 + rng.uniform(0.0, 1.2), 3), False, False, ver,
    )


def _lot_readings(lot: str, kettle: str, count: int = 24, steam_a: float = 4.2, steam_b: float = 4.6, ver: str = "v1") -> list[KettleProbeReading]:
    chambers = ("CH-A1", "CH-B2", "CH-C3")
    readings: list[KettleProbeReading] = []
    for idx in range(count):
        chamber = chambers[idx % 3]
        steam = steam_a if chamber == "CH-A1" else steam_b
        choked = idx in (7, 18)  # blocked feed-chute slots that must contribute zero
        readings.append(_probe(idx + 1, lot, kettle, chamber, steam=steam, choked=choked, ver=ver))
    return readings


class TestLotAndSteamAlignment(unittest.TestCase):
    def setUp(self) -> None:
        self.feeder = StuccoFeederService()
        self.norm = HydrateNormService()
        self.merger = CalcineMergeService(self.norm)
        self.scale = self.norm.build_scale_from_rule(KilnRuleVersion("v1", "KETTLE-01"))

    def test_chamber_shards_match_whole_lot_direct_report(self) -> None:
        readings = _lot_readings("LOT-ALIGN", "KETTLE-01")

        # Whole-lot direct reporting: one full batch.
        direct = self.merger.align_and_reduce_shards(
            self.feeder.build_microbatch_shards(readings, batch_size=len(readings)), self.scale
        )
        # Per-chamber shard reporting, gathered and merged after every shard has arrived.
        chamber_shards = self.feeder.build_chamber_shards(readings)
        gathered = self.merger.align_and_reduce_shards(chamber_shards, self.scale)
        # Disordered microbatch arrival with padding must converge to the same numbers.
        shuffled = list(readings)
        random.Random(31337).shuffle(shuffled)
        disordered = self.merger.align_and_reduce_shards(
            self.feeder.build_microbatch_shards(shuffled, batch_size=5, pad_to_batch_size=True), self.scale
        )

        for candidate in (gathered, disordered):
            self.assertEqual(candidate.hemihydrate_pct, direct.hemihydrate_pct)
            self.assertEqual(candidate.anhydrite_pct, direct.anhydrite_pct)
            self.assertEqual(candidate.purity_std_pct, direct.purity_std_pct)
            self.assertEqual(candidate.total_feed_tph, direct.total_feed_tph)
            self.assertEqual(candidate.steam_bar, direct.steam_bar)
            self.assertEqual(candidate.canonical_digest, direct.canonical_digest)

        # Steam setting is the exact feed-weighted mean of the active chamber steam settings,
        # excluding zero-contribution choked slots.
        self.assertGreater(direct.steam_bar, Decimal("0"))
        self.assertNotEqual(direct.steam_bar, Decimal("4.200000"))

    def test_choked_and_disordered_collection_keeps_lot_purity_and_steam(self) -> None:
        readings = _lot_readings("LOT-CHOKE", "KETTLE-01")
        direct = self.merger.align_and_reduce_shards(
            self.feeder.build_microbatch_shards(readings, batch_size=len(readings), pad_to_batch_size=True),
            self.scale,
        )
        # Feed readings in scrambled order and split into padded microbatches.
        shuffled = list(readings)
        random.Random(4242).shuffle(shuffled)
        shards = self.feeder.build_microbatch_shards(shuffled, batch_size=4, pad_to_batch_size=True)
        partials = [self.merger.reduce_batch(self.norm.align_shard(s, self.scale)) for s in shards]
        merged = self.merger.merge_partials(partials)
        from gypsum_kettle.calcine_merge.bed_reducer import finalize_partial_aggregate

        finalized = finalize_partial_aggregate(merged)
        self.assertEqual(finalized.hemihydrate_pct, direct.hemihydrate_pct)
        self.assertEqual(finalized.steam_bar, direct.steam_bar)
        self.assertEqual(finalized.choked_ignored, direct.choked_ignored)
        self.assertGreater(finalized.choked_ignored, 0)

    def test_merging_different_lots_same_kettle_raises_lot_mismatch(self) -> None:
        data_a = _lot_readings("LOT-A", "KETTLE-01", count=6)
        data_b = _lot_readings("LOT-B", "KETTLE-01", count=6)
        p_a = self.merger.reduce_batch(
            self.norm.align_shard(self.feeder.build_microbatch_shards(data_a, 6)[0], self.scale)
        )
        p_b = self.merger.reduce_batch(
            self.norm.align_shard(self.feeder.build_microbatch_shards(data_b, 6)[0], self.scale)
        )
        with self.assertRaises(LotMismatchError):
            self.merger.merge_partials([p_a, p_b])

    def test_same_named_lot_on_two_kettles_keeps_independent_steam_ledgers(self) -> None:
        reg = KilnRegistryService(":memory:")
        try:
            for kettle in ("KETTLE-01", "KETTLE-02"):
                reg.register_rule_version(
                    KilnRuleVersion("v1", kettle, base_steam_bar=4.2), activate=True
                )
            schedulers = {
                kettle: SteamSchedulerService(reg, ScheduleConfig(target_accum_steps=1, max_step_bar=Decimal("0.30")))
                for kettle in ("KETTLE-01", "KETTLE-02")
            }
            # Both kettles report a calcine lot carrying the SAME lot name concurrently.
            for kettle, purity in (("KETTLE-01", "92.000000"), ("KETTLE-02", "95.500000")):
                scale = self.norm.build_scale_from_rule(KilnRuleVersion("v1", kettle))
                readings = _lot_readings("LOT-SHARED-NAME", kettle, count=8)
                report = self.merger.align_and_reduce_shards(
                    self.feeder.build_microbatch_shards(readings, batch_size=8), scale
                )
                # Re-tag purity through a reduced report with the same canonical lot name.
                from gypsum_kettle.calcine_merge.contracts import ReducedPurityReport

                tagged = ReducedPurityReport(
                    calcine_lot="LOT-SHARED-NAME", kettle_id=kettle, rule_version="v1",
                    active_count=report.active_count, padding_ignored=report.padding_ignored,
                    choked_ignored=report.choked_ignored, hemihydrate_pct=Decimal(purity),
                    anhydrite_pct=report.anhydrite_pct, purity_std_pct=report.purity_std_pct,
                    total_feed_tph=report.total_feed_tph, canonical_digest=report.canonical_digest,
                    steam_bar=report.steam_bar,
                )
                schedulers[kettle].accumulate_microbatch(tagged)
                schedulers[kettle].apply_steam_step(kettle, force=True)

            steps_1 = reg.list_steam_steps("KETTLE-01")
            steps_2 = reg.list_steam_steps("KETTLE-02")
            self.assertEqual(len(steps_1), 1)
            self.assertEqual(len(steps_2), 1)
            self.assertEqual(steps_1[0].kettle_id, "KETTLE-01")
            self.assertEqual(steps_2[0].kettle_id, "KETTLE-02")
            # Opposite purity errors drive the steam targets in opposite directions: no cross-talk.
            self.assertNotEqual(steps_1[0].next_steam_bar, steps_2[0].next_steam_bar)
            self.assertGreater(steps_1[0].next_steam_bar, Decimal("4.2"))
            self.assertLess(steps_2[0].next_steam_bar, Decimal("4.2"))
            # Each ledger row carries the shared lot name but stays scoped to its own kettle.
            self.assertIn("LOT-SHARED-NAME", steps_1[0].pending_lots)
            self.assertIn("LOT-SHARED-NAME", steps_2[0].pending_lots)
        finally:
            reg.close()

    def test_cross_kettle_partial_merge_is_rejected_even_with_same_lot_name(self) -> None:
        data_1 = _lot_readings("LOT-X", "KETTLE-01", count=6)
        data_2 = _lot_readings("LOT-X", "KETTLE-02", count=6)
        scale_2 = self.norm.build_scale_from_rule(KilnRuleVersion("v1", "KETTLE-02"))
        p1 = self.merger.reduce_batch(
            self.norm.align_shard(self.feeder.build_microbatch_shards(data_1, 6)[0], self.scale)
        )
        p2 = self.merger.reduce_batch(
            self.norm.align_shard(self.feeder.build_microbatch_shards(data_2, 6)[0], scale_2)
        )
        with self.assertRaises(MergeCompatibilityError):
            self.merger.merge_partials([p1, p2])


if __name__ == "__main__":
    unittest.main()
