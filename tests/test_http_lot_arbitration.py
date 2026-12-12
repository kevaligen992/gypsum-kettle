"""HTTP-level integration tests for lot mismatch rejection and early-adjust arbitration."""

from __future__ import annotations

import unittest

from gypsum_kettle.http_api import KettleApiRouter


def _reading(seq: int, lot: str, chamber: str = "CH-A1", temp: float = 155.0) -> dict:
    return {
        "probe_seq": seq,
        "calcine_lot": lot,
        "chamber_id": chamber,
        "bed_temp_c": temp,
        "airflow_kpa": 22.0,
        "crystal_water_pct": 6.21,
        "feed_tph": 12.0,
        "anhydrite_pct": 1.2,
        "steam_bar": 4.2,
    }


class TestHttpLotAndArbitration(unittest.TestCase):
    def setUp(self) -> None:
        self.router = KettleApiRouter(db_path=":memory:")

    def tearDown(self) -> None:
        self.router.close()

    def test_batch_response_exposes_aligned_steam_setting(self) -> None:
        body = {
            "kettle_id": "KETTLE-01",
            "commit_key": "STEAM-ALIGN-1",
            "batch_size": 4,
            "readings": [_reading(1, "LOT-SA"), _reading(2, "LOT-SA", chamber="CH-B2")],
        }
        code, res = self.router.dispatch("POST", "/api/kettles/batches", body)
        self.assertEqual(code, 200)
        self.assertIn("steam_bar", res["report"])
        self.assertGreater(res["report"]["steam_bar"], 0.0)
        # A durable steam step ledger row is written for the committed batch.
        self.assertEqual(len(self.router.registry.list_steam_steps("KETTLE-01")), 1)

    def test_two_kettles_same_lot_name_keep_separate_checkpoints_and_ledgers(self) -> None:
        for kettle in ("KETTLE-01", "KETTLE-02"):
            body = {
                "kettle_id": kettle,
                "commit_key": f"{kettle}:SHARED:v1",
                "batch_size": 2,
                "readings": [_reading(1, "LOT-SHARED"), _reading(2, "LOT-SHARED", chamber="CH-B2")],
            }
            code, res = self.router.dispatch("POST", "/api/kettles/batches", body)
            self.assertEqual(code, 200, res)
            self.assertTrue(res["evaluation"]["passed"])
        steps_1 = self.router.registry.list_steam_steps("KETTLE-01")
        steps_2 = self.router.registry.list_steam_steps("KETTLE-02")
        self.assertEqual(len(steps_1), 1)
        self.assertEqual(len(steps_2), 1)
        self.assertEqual(steps_1[0].kettle_id, "KETTLE-01")
        self.assertEqual(steps_2[0].kettle_id, "KETTLE-02")

    def test_records_without_kettle_id_are_stamped_to_path_kettle(self) -> None:
        # Readings deliberately omit kettle_id; the path-level kettle must win over the parser default.
        body = {
            "kettle_id": "KETTLE-02",
            "commit_key": "STAMP-1",
            "batch_size": 2,
            "readings": [_reading(1, "LOT-STAMP"), _reading(2, "LOT-STAMP", chamber="CH-B2")],
        }
        code, res = self.router.dispatch("POST", "/api/kettles/batches", body)
        self.assertEqual(code, 200, res)
        self.assertEqual(res["report"]["kettle_id"], "KETTLE-02")
        # The pressure adjustment lands on KETTLE-02, not on the parser-default KETTLE-01.
        self.assertEqual(len(self.router.registry.list_steam_steps("KETTLE-02")), 1)
        self.assertEqual(self.router.registry.list_steam_steps("KETTLE-01"), [])

    def test_same_version_id_coexists_across_kettles_under_composite_key(self) -> None:
        from gypsum_kettle.kiln_registry import KilnRuleVersion

        for kettle in ("KETTLE-01", "KETTLE-02", "KETTLE-03"):
            self.router.registry.register_rule_version(
                KilnRuleVersion("v1", kettle, base_steam_bar=4.2), activate=True
            )
        for kettle in ("KETTLE-01", "KETTLE-02", "KETTLE-03"):
            rule = self.router.registry.get_active_rule(kettle)
            self.assertEqual(rule.version_id, "v1")
            self.assertEqual(rule.kettle_id, kettle)

    def test_early_adjust_blocked_is_reported_as_conflict(self) -> None:
        from decimal import Decimal

        from gypsum_kettle.calcine_merge.contracts import ReducedPurityReport
        from gypsum_kettle.steam_scheduler import EarlyAdjustBlockedError, ScheduleConfig, SteamSchedulerService

        # A dedicated scheduler with a 3-step quota so two cycles stay below the full quota.
        scheduler = SteamSchedulerService(
            self.router.registry, ScheduleConfig(target_accum_steps=3)
        )
        for idx in range(2):
            report = ReducedPurityReport(
                calcine_lot=f"LOT-E{idx}", kettle_id="KETTLE-01", rule_version="v1", active_count=4,
                padding_ignored=0, choked_ignored=0, hemihydrate_pct=Decimal("93.800000"),
                anhydrite_pct=Decimal("1.20"), purity_std_pct=Decimal("0.05"),
                total_feed_tph=Decimal("20.0"), canonical_digest=f"dig-e{idx}",
            )
            scheduler.accumulate_microbatch(report)
        # A sub-threshold (+5%) feed change must be denied by the system arbitration.
        with self.assertRaises(EarlyAdjustBlockedError):
            scheduler.apply_steam_step("KETTLE-01", early_feed_tph=Decimal("21.0"))
        self.assertEqual(self.router.registry.list_steam_steps("KETTLE-01"), [])


if __name__ == "__main__":
    unittest.main()
