"""Pure stdlib HTTP JSON API and ThreadingHTTPServer for Gypsum Kettle operations."""

from __future__ import annotations

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from dataclasses import replace
from typing import Any, Optional
from urllib.parse import parse_qs, urlparse

from gypsum_kettle.calcine_merge import CalcineMergeService, LotMismatchError, MergeCompatibilityError
from gypsum_kettle.gypsum_bench import GypsumBenchService
from gypsum_kettle.hydrate_norm import CalibrationVersionError, HydrateNormService
from gypsum_kettle.kiln_registry import (
    IdempotencyConflictError,
    KilnRegistryService,
    KilnRuleVersion,
    OptimisticLockError,
    VersionNotFoundError,
)
from gypsum_kettle.phase_warden import PhaseWardenError, PhaseWardenService, StaleVersionRejectedError
from gypsum_kettle.steam_scheduler import (
    EarlyAdjustBlockedError,
    ScheduleConfig,
    StaleVersionAccumError,
    SteamScheduleError,
    SteamSchedulerService,
)
from gypsum_kettle.stucco_feeder import FeederWindowError, StuccoFeederService

ROUTES_CATALOG: tuple[dict[str, str], ...] = (
    {"method": "GET", "path": "/healthz", "summary": "Service liveness and active default kettle rule"},
    {"method": "GET", "path": "/routes", "summary": "Registered HTTP routes"},
    {"method": "POST", "path": "/api/kettles/batches", "summary": "Ingest, align, reduce, gate, and commit kettle batch"},
    {"method": "GET", "path": "/api/kettles/checkpoints", "summary": "Inspect kettle checkpoint revision and quarantines"},
    {"method": "POST", "path": "/api/kettles/versions/rollback", "summary": "Roll back active kettle rule and isolate accumulators"},
    {"method": "POST", "path": "/api/kettles/reconcile", "summary": "Run batch reconciliation audit or 5-mode equivalence replay"},
)


class KettleApiRouter:
    """Testable pure-Python HTTP route dispatcher backed by SQLite WAL registry."""

    def __init__(self, db_path: str = ":memory:", default_kettle: str = "KETTLE-01") -> None:
        self.default_kettle = default_kettle
        self.registry = KilnRegistryService(db_path=db_path)
        self.feeder = StuccoFeederService()
        self.norm = HydrateNormService()
        self.merger = CalcineMergeService(self.norm)
        self.scheduler = SteamSchedulerService(self.registry, ScheduleConfig(target_accum_steps=1))
        self.warden = PhaseWardenService(self.registry, self.scheduler)
        self.bench = GypsumBenchService()
        self._ensure_default_rule(default_kettle)

    def _ensure_default_rule(self, kettle_id: str) -> KilnRuleVersion:
        try:
            return self.registry.get_active_rule(kettle_id)
        except VersionNotFoundError:
            return self.registry.register_rule_version(
                KilnRuleVersion(version_id="v1", kettle_id=kettle_id), activate=True
            )

    def close(self) -> None:
        self.registry.close()

    def dispatch(self, method: str, raw_path: str, body: Optional[dict[str, Any]] = None) -> tuple[int, dict[str, Any]]:
        """Dispatch an HTTP method + path + parsed JSON body into (status_code, json_payload)."""
        parsed = urlparse(raw_path)
        path = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query)
        payload = body if isinstance(body, dict) else {}

        try:
            if method == "GET" and path == "/healthz":
                rule = self._ensure_default_rule(self.default_kettle)
                return int(HTTPStatus.OK), {
                    "status": "ok", "service": "gypsum_kettle",
                    "default_kettle": self.default_kettle, "active_version": rule.version_id,
                    "journal_mode": self.registry.journal_mode,
                }
            if method == "GET" and path == "/routes":
                return int(HTTPStatus.OK), {"routes": list(ROUTES_CATALOG)}
            if method == "POST" and path == "/api/kettles/batches":
                return self._handle_post_batch(payload)
            if method == "GET" and path == "/api/kettles/checkpoints":
                kettle_id = query.get("kettle_id", [self.default_kettle])[0]
                return self._handle_get_checkpoint(kettle_id)
            if method == "POST" and path == "/api/kettles/versions/rollback":
                return self._handle_rollback(payload)
            if method == "POST" and path == "/api/kettles/reconcile":
                return self._handle_reconcile(payload)
            return int(HTTPStatus.NOT_FOUND), {"error": "route_not_found", "path": path}
        except (IdempotencyConflictError, OptimisticLockError, StaleVersionRejectedError, StaleVersionAccumError, EarlyAdjustBlockedError) as exc:
            return int(HTTPStatus.CONFLICT), {"error": type(exc).__name__, "message": str(exc)}
        except VersionNotFoundError as exc:
            return int(HTTPStatus.NOT_FOUND), {"error": type(exc).__name__, "message": str(exc)}
        except (FeederWindowError, CalibrationVersionError, MergeCompatibilityError, LotMismatchError, SteamScheduleError, PhaseWardenError, ValueError) as exc:
            return int(HTTPStatus.BAD_REQUEST), {"error": type(exc).__name__, "message": str(exc)}

    def _handle_post_batch(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        kettle_id = str(payload.get("kettle_id", self.default_kettle))
        active_rule = self._ensure_default_rule(kettle_id)
        raw_readings = payload.get("readings")
        if not isinstance(raw_readings, list) or not raw_readings:
            raise ValueError("Field 'readings' must be a non-empty list")
        rule_ver = str(payload.get("rule_version", active_rule.version_id))
        batch_size = int(payload.get("batch_size", max(len(raw_readings), 1)))
        commit_key = payload.get("commit_key")

        readings = self.feeder.parse_raw_payload(raw_readings, default_version=rule_ver)
        # The path-level kettle_id is authoritative; stamp it onto every reading so a payload
        # that omits per-record kettle_id can never be attributed to another kettle's ledger.
        readings = [
            reading if reading.kettle_id == kettle_id else replace(reading, kettle_id=kettle_id)
            for reading in readings
        ]
        shards = self.feeder.build_microbatch_shards(readings, batch_size=batch_size, pad_to_batch_size=True)
        scale = self.norm.build_scale_from_rule(active_rule)
        report = self.merger.align_and_reduce_shards(shards, scale)
        evaluation = self.warden.evaluate_and_commit_lot(report, commit_key=str(commit_key) if commit_key else None)

        step_dict: Optional[dict[str, Any]] = None
        if evaluation.passed and evaluation.commit_created:
            clean_report = self.merger.align_and_reduce_shards(shards, scale, chamber_weights=evaluation.chamber_weights)
            self.scheduler.accumulate_microbatch(clean_report)
            decision = self.scheduler.apply_steam_step(kettle_id, force=True)
            step_dict = decision.to_dict() if decision is not None else None

        cp = self.registry.get_checkpoint(kettle_id)
        return int(HTTPStatus.OK), {
            "report": report.to_dict(),
            "evaluation": evaluation.to_dict(),
            "steam_step": step_dict,
            "checkpoint": cp.to_dict(),
        }

    def _handle_get_checkpoint(self, kettle_id: str) -> tuple[int, dict[str, Any]]:
        cp = self.registry.get_checkpoint(kettle_id)
        rule = self.registry.get_active_rule(kettle_id)
        commits = self.registry.list_active_commits(kettle_id, version_id=rule.version_id)
        quarantines = self.registry.list_quarantines(kettle_id)
        return int(HTTPStatus.OK), {
            "checkpoint": cp.to_dict(),
            "active_rule": rule.to_dict(),
            "active_commit_count": len(commits),
            "quarantines": [q.to_dict() for q in quarantines],
        }

    def _handle_rollback(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        kettle_id = str(payload.get("kettle_id", self.default_kettle))
        target_version = str(payload.get("target_version_id", "")).strip()
        if not target_version:
            raise ValueError("Field 'target_version_id' is required")
        result = self.warden.rollback_and_isolate(kettle_id, target_version)
        return int(HTTPStatus.OK), {"rollback": result.to_dict()}

    def _handle_reconcile(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        mode = str(payload.get("mode", "audit"))
        kettle_id = str(payload.get("kettle_id", self.default_kettle))
        calcine_lot = str(payload.get("calcine_lot", "LOT-RECONCILE-01"))
        rule = self._ensure_default_rule(kettle_id)
        raw_readings = payload.get("readings")
        if isinstance(raw_readings, list) and raw_readings:
            readings = self.feeder.parse_raw_payload(raw_readings, default_version=rule.version_id)
        else:
            count = int(payload.get("count", 24))
            readings = self.bench.generate_sample_readings(count=count, kettle_id=kettle_id, calcine_lot=calcine_lot, rule_version=rule.version_id)
        if mode == "five_mode":
            replay = self.bench.run_five_mode_replay(readings, rule=rule)
            return int(HTTPStatus.OK), {"mode": "five_mode", "replay": replay.to_dict()}
        audit = self.bench.run_reconcile_audit(readings, registry=self.registry)
        return int(HTTPStatus.OK), {"mode": "audit", "audit": audit.to_dict()}


def create_http_server(host: str = "127.0.0.1", port: int = 18606, db_path: str = ":memory:") -> tuple[ThreadingHTTPServer, KettleApiRouter]:
    """Create a ThreadingHTTPServer bound to (host, port) backed by KettleApiRouter."""
    router = KettleApiRouter(db_path=db_path)

    class _Handler(BaseHTTPRequestHandler):
        def _send_json(self, code: int, data: dict[str, Any]) -> None:
            raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            code, data = router.dispatch("GET", self.path)
            self._send_json(code, data)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(length) if length > 0 else b"{}"
            try:
                parsed = json.loads(raw_body.decode("utf-8")) if raw_body.strip() else {}
            except json.JSONDecodeError as exc:
                self._send_json(int(HTTPStatus.BAD_REQUEST), {"error": "InvalidJSON", "message": str(exc)})
                return
            code, data = router.dispatch("POST", self.path, parsed)
            self._send_json(code, data)

        def log_message(self, format: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer((host, port), _Handler)
    return server, router
