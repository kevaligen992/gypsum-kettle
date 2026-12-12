"""Command-line interface for Gypsum Kettle demo, benchmark, fault-replay, and HTTP server."""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Optional, Sequence

from gypsum_kettle.gypsum_bench import GypsumBenchService
from gypsum_kettle.http_api import create_http_server
from gypsum_kettle.kiln_registry import KilnRegistryService, KilnRuleVersion


def build_parser() -> argparse.ArgumentParser:
    """Build argument parser supporting demo, bench, fault-replay, and serve commands."""
    parser = argparse.ArgumentParser(prog="gypsum_kettle", description="Fluidized-bed gypsum kettle purity alignment CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_demo = sub.add_parser("demo", help="Run full kettle pipeline on realistic multi-chamber dataset")
    p_demo.add_argument("--db", default=":memory:", help="SQLite ledger path (default :memory:)")
    p_demo.add_argument("--items", type=int, default=36, help="Number of probe readings to simulate")
    p_demo.add_argument("--batch-size", type=int, default=8, help="Microbatch width")

    p_bench = sub.add_parser("bench", help="Run O(N) linear scaling and memory benchmark")
    p_bench.add_argument("--items", type=int, default=1000, help="Total probe readings to process")
    p_bench.add_argument("--batch-size", type=int, default=32, help="Microbatch width")

    p_replay = sub.add_parser("fault-replay", help="Replay 5-mode equivalence and version-swap isolation")
    p_replay.add_argument("--items", type=int, default=40, help="Number of probe readings to replay")

    p_serve = sub.add_parser("serve", help="Run multi-threaded HTTP JSON API server")
    p_serve.add_argument("--host", default="0.0.0.0", help="Bind host address")
    p_serve.add_argument("--port", type=int, default=18606, help="Bind port")
    p_serve.add_argument("--db", default=os.environ.get("GYPSUM_DB_PATH", ":memory:"), help="SQLite ledger path")

    return parser


def run_demo(db_path: str = ":memory:", items: int = 36, batch_size: int = 8) -> dict[str, object]:
    """Execute end-to-end pipeline with overburn chamber quarantine and reconciliation."""
    bench = GypsumBenchService()
    reg = KilnRegistryService(db_path=db_path)
    try:
        reg.register_rule_version(KilnRuleVersion(version_id="v1", kettle_id="KETTLE-01"), activate=True)
        readings = bench.generate_sample_readings(
            count=items, kettle_id="KETTLE-01", calcine_lot="LOT-DEMO-1707", rule_version="v1",
            include_overburn=True, include_choked=True,
        )
        audit = bench.run_reconcile_audit(readings, registry=reg, batch_size=batch_size)
        return {"command": "demo", "audit": audit.to_dict()}
    finally:
        reg.close()


def run_bench(items: int = 1000, batch_size: int = 32) -> dict[str, object]:
    """Execute throughput, P95 latency, memory peak, and O(N) scaling benchmark."""
    bench = GypsumBenchService()
    report = bench.run_linear_benchmark(items=items, batch_size=batch_size)
    return {"command": "bench", "benchmark": report.to_dict()}


def run_fault_replay(items: int = 40) -> dict[str, object]:
    """Execute 5-mode equivalence replay plus version-swap dirty-batch isolation verification."""
    bench = GypsumBenchService()
    readings = bench.generate_sample_readings(
        count=items, kettle_id="KETTLE-01", calcine_lot="LOT-REPLAY-1707", rule_version="v1",
        include_overburn=True, include_choked=True,
    )
    report = bench.run_five_mode_replay(readings, rule=KilnRuleVersion(version_id="v1", kettle_id="KETTLE-01"))
    return {"command": "fault-replay", "replay": report.to_dict()}


def main(argv: Optional[Sequence[str]] = None) -> int:
    """CLI entrypoint returning process exit status."""
    args = build_parser().parse_args(argv)
    if args.command == "demo":
        print(json.dumps(run_demo(args.db, args.items, args.batch_size), indent=2, ensure_ascii=False))
        return 0
    if args.command == "bench":
        print(json.dumps(run_bench(args.items, args.batch_size), indent=2, ensure_ascii=False))
        return 0
    if args.command == "fault-replay":
        result = run_fault_replay(args.items)
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0 if result["replay"]["passed"] else 1  # type: ignore[index]
    if args.command == "serve":
        server, router = create_http_server(host=args.host, port=args.port, db_path=args.db)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
            router.close()
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
