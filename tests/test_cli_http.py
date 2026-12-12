"""End-to-end tests for CLI subcommands, direct HTTP dispatch, and live server smoke test."""

from __future__ import annotations

import io
import json
import threading
import unittest
from contextlib import redirect_stdout
from urllib.request import Request, urlopen

from gypsum_kettle.cli import main as cli_main
from gypsum_kettle.http_api import KettleApiRouter, create_http_server
from gypsum_kettle.kiln_registry import KilnRuleVersion


class TestCliAndHttp(unittest.TestCase):
    def test_cli_demo_outputs_valid_json_diagnostics(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_main(["demo", "--items", "24", "--batch-size", "6"])
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["command"], "demo")
        self.assertTrue(payload["audit"]["aligned"])
        self.assertIn("reconcile_digest", payload["audit"])

    def test_cli_bench_outputs_throughput_p95_and_memory(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_main(["bench", "--items", "200", "--batch-size", "25"])
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        bench = payload["benchmark"]
        self.assertEqual(bench["items"], 200)
        self.assertGreater(bench["throughput_items_per_sec"], 0.0)
        self.assertGreater(bench["peak_memory_kb"], 0.0)

    def test_cli_fault_replay_exits_zero_and_passes_five_modes(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_main(["fault-replay", "--items", "28"])
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        self.assertTrue(payload["replay"]["passed"])
        self.assertEqual(payload["replay"]["max_purity_drift"], 0.0)

    def test_http_direct_dispatch_batch_checkpoint_and_reconcile(self) -> None:
        router = KettleApiRouter(db_path=":memory:")
        try:
            code, health = router.dispatch("GET", "/healthz")
            self.assertEqual(code, 200)
            self.assertEqual(health["status"], "ok")

            code, routes = router.dispatch("GET", "/routes")
            self.assertEqual(code, 200)
            self.assertGreaterEqual(len(routes["routes"]), 5)

            batch_body = {
                "kettle_id": "KETTLE-01",
                "commit_key": "K1:LOT-HTTP:v1",
                "batch_size": 4,
                "readings": [
                    {"probe_seq": 1, "calcine_lot": "LOT-HTTP", "chamber_id": "CH-A1", "bed_temp_c": 155.1, "airflow_kpa": 22.0, "crystal_water_pct": 6.20, "feed_tph": 12.0, "anhydrite_pct": 1.2},
                    {"probe_seq": 2, "calcine_lot": "LOT-HTTP", "chamber_id": "CH-B2", "bed_temp_c": 155.3, "airflow_kpa": 22.2, "crystal_water_pct": 6.22, "feed_tph": 12.5, "anhydrite_pct": 1.3},
                ],
            }
            code, res = router.dispatch("POST", "/api/kettles/batches", batch_body)
            self.assertEqual(code, 200)
            self.assertTrue(res["evaluation"]["passed"])
            self.assertIsNotNone(res["steam_step"])

            code, cp = router.dispatch("GET", "/api/kettles/checkpoints?kettle_id=KETTLE-01")
            self.assertEqual(code, 200)
            self.assertEqual(cp["active_commit_count"], 1)

            code, rec = router.dispatch("POST", "/api/kettles/reconcile", {"mode": "five_mode", "count": 20})
            self.assertEqual(code, 200)
            self.assertTrue(rec["replay"]["passed"])
        finally:
            router.close()

    def test_http_direct_dispatch_rollback_and_idempotency_conflict(self) -> None:
        router = KettleApiRouter(db_path=":memory:")
        try:
            router.registry.register_rule_version(KilnRuleVersion("v2", "KETTLE-01", base_steam_bar=4.5), activate=True)
            code, rb = router.dispatch("POST", "/api/kettles/versions/rollback", {"kettle_id": "KETTLE-01", "target_version_id": "v1"})
            self.assertEqual(code, 200)
            self.assertEqual(rb["rollback"]["active_version_id"], "v1")

            r_a = [{"probe_seq": 1, "calcine_lot": "LOT-DUP", "chamber_id": "CH-A1", "bed_temp_c": 155.0, "airflow_kpa": 22.0, "crystal_water_pct": 6.21, "feed_tph": 11.0, "anhydrite_pct": 1.2}]
            r_b = [{"probe_seq": 1, "calcine_lot": "LOT-DUP", "chamber_id": "CH-A1", "bed_temp_c": 157.0, "airflow_kpa": 22.0, "crystal_water_pct": 6.21, "feed_tph": 11.0, "anhydrite_pct": 1.5}]
            c1, _ = router.dispatch("POST", "/api/kettles/batches", {"commit_key": "DUP-KEY", "readings": r_a})
            c2, err = router.dispatch("POST", "/api/kettles/batches", {"commit_key": "DUP-KEY", "readings": r_b})
            self.assertEqual(c1, 200)
            self.assertEqual(c2, 409)
            self.assertEqual(err["error"], "IdempotencyConflictError")
        finally:
            router.close()

    def test_live_threading_http_server_smoke_on_ephemeral_port(self) -> None:
        server, router = create_http_server(host="127.0.0.1", port=0, db_path=":memory:")
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        try:
            with urlopen(f"http://127.0.0.1:{port}/healthz", timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                health = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(health["service"], "gypsum_kettle")

            req = Request(
                f"http://127.0.0.1:{port}/api/kettles/reconcile",
                data=json.dumps({"mode": "audit", "count": 16}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urlopen(req, timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                body = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(body["audit"]["aligned"])
        finally:
            server.shutdown()
            server.server_close()
            router.close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
