"""Public service facade for kettle rule versions, commits, checkpoints, and quarantines."""

from __future__ import annotations

from decimal import Decimal
import json
import sqlite3
from typing import Optional

from gypsum_kettle.kiln_registry.contracts import (
    BatchCommitRecord,
    IdempotencyConflictError,
    KilnCheckpoint,
    KilnRuleVersion,
    OptimisticLockError,
    QuarantineShardRecord,
    SteamStepRecord,
    ThermalAccumSnapshot,
    VersionNotFoundError,
)
from gypsum_kettle.kiln_registry.registry_wal import KilnWalConnection, compute_checkpoint_digest


class KilnRegistryService:
    """Transactional ledger managing kettle parameter versions and aligned checkpoints."""

    def __init__(self, db_path: str = ":memory:") -> None:
        self._wal = KilnWalConnection(db_path=db_path)

    @property
    def journal_mode(self) -> str:
        return self._wal.journal_mode()

    def close(self) -> None:
        self._wal.close()

    def register_rule_version(self, rule: KilnRuleVersion, activate: bool = True) -> KilnRuleVersion:
        """Persist a rule version and optionally activate it atomically for its kettle."""
        seq = self._wal.next_seq()
        status = "ACTIVE" if activate else "STANDBY"
        conn = self._wal.connection
        with conn:
            if activate:
                conn.execute("UPDATE kiln_rule_versions SET status='SUPERSEDED' WHERE kettle_id=? AND status='ACTIVE'", (rule.kettle_id,))
            conn.execute(
                "INSERT OR REPLACE INTO kiln_rule_versions VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (rule.version_id, rule.kettle_id, rule.target_temp_c, rule.temp_span_c, rule.target_airflow_kpa,
                 rule.airflow_span_kpa, rule.base_steam_bar, rule.drift_limit_pct, rule.anhydrite_cap_pct, status, seq),
            )
            if activate:
                self._bind_checkpoint(conn, rule.kettle_id, rule.version_id, rule.base_steam_bar)
        return self.get_rule_version(rule.version_id, rule.kettle_id)

    def _bind_checkpoint(self, conn: sqlite3.Connection, kettle_id: str, version_id: str, base_steam_bar: float) -> None:
        row = conn.execute("SELECT revision, step_count, purity_ema FROM kiln_checkpoints WHERE kettle_id=?", (kettle_id,)).fetchone()
        steam = Decimal(str(base_steam_bar))
        if row is None:
            purity = Decimal("94.000000")
            digest = compute_checkpoint_digest([kettle_id, version_id, "1", "0", str(steam), str(purity)])
            conn.execute("INSERT INTO kiln_checkpoints VALUES (?,?,1,0,'0',?,?,?)", (kettle_id, version_id, str(steam), str(purity), digest))
            return
        new_rev = int(row["revision"]) + 1
        purity = Decimal(str(row["purity_ema"]))
        digest = compute_checkpoint_digest([kettle_id, version_id, str(new_rev), str(row["step_count"]), str(steam), str(purity)])
        conn.execute(
            "UPDATE kiln_checkpoints SET version_id=?, revision=?, thermal_load_acc='0', steam_target_bar=?, digest=? WHERE kettle_id=?",
            (version_id, new_rev, str(steam), digest, kettle_id),
        )

    def get_rule_version(self, version_id: str, kettle_id: Optional[str] = None) -> KilnRuleVersion:
        if kettle_id is None:
            row = self._wal.connection.execute(
                "SELECT * FROM kiln_rule_versions WHERE version_id=? ORDER BY created_seq DESC LIMIT 1",
                (version_id,),
            ).fetchone()
        else:
            row = self._wal.connection.execute(
                "SELECT * FROM kiln_rule_versions WHERE version_id=? AND kettle_id=?",
                (version_id, kettle_id),
            ).fetchone()
        if row is None:
            raise VersionNotFoundError(f"Unknown kiln rule version: {version_id}")
        return self._to_rule(row)

    def get_active_rule(self, kettle_id: str) -> KilnRuleVersion:
        row = self._wal.connection.execute(
            "SELECT version_id FROM kiln_rule_versions WHERE kettle_id=? AND status='ACTIVE' ORDER BY created_seq DESC LIMIT 1",
            (kettle_id,),
        ).fetchone()
        if row is None:
            raise VersionNotFoundError(f"No active kiln rule version for kettle {kettle_id}")
        return self.get_rule_version(str(row["version_id"]), kettle_id)

    def rollback_rule_version(self, kettle_id: str, target_version_id: str) -> KilnRuleVersion:
        """Atomically roll back active rule to target_version_id and advance checkpoint revision."""
        target = self.get_rule_version(target_version_id, kettle_id)
        if target.kettle_id != kettle_id:
            raise VersionNotFoundError(f"Version {target_version_id} does not belong to {kettle_id}")
        conn = self._wal.connection
        with conn:
            conn.execute("UPDATE kiln_rule_versions SET status='ROLLED_BACK' WHERE kettle_id=? AND status='ACTIVE' AND version_id!=?", (kettle_id, target_version_id))
            conn.execute("UPDATE kiln_rule_versions SET status='ACTIVE' WHERE version_id=? AND kettle_id=?", (target_version_id, kettle_id))
            self._bind_checkpoint(conn, kettle_id, target.version_id, target.base_steam_bar)
        return self.get_rule_version(target_version_id, kettle_id)

    def record_batch_commit(self, record: BatchCommitRecord) -> tuple[BatchCommitRecord, bool]:
        """Persist a batch commit idempotently. Returns (record, created_new)."""
        conn = self._wal.connection
        existing = conn.execute("SELECT * FROM calcine_batch_commits WHERE commit_key=?", (record.commit_key,)).fetchone()
        if existing is not None:
            if existing["payload_digest"] != record.payload_digest:
                raise IdempotencyConflictError(f"Commit key {record.commit_key} conflicts with existing digest")
            return self._to_commit(existing), False
        seq = self._wal.next_seq()
        with conn:
            conn.execute(
                "INSERT INTO calcine_batch_commits VALUES (?,?,?,?,?,?,?,?,?,?)",
                (record.commit_key, record.calcine_lot, record.kettle_id, record.version_id, record.payload_digest,
                 str(record.hemihydrate_pct), str(record.anhydrite_pct), record.active_slots, record.state, seq),
            )
        return self._to_commit(conn.execute("SELECT * FROM calcine_batch_commits WHERE commit_key=?", (record.commit_key,)).fetchone()), True

    def retract_batch_commit(self, kettle_id: str, calcine_lot: str) -> Optional[BatchCommitRecord]:
        """Mark a previously committed lot as RETRACTED after late XRD lab review."""
        conn = self._wal.connection
        row = conn.execute(
            "SELECT commit_key FROM calcine_batch_commits WHERE kettle_id=? AND calcine_lot=? AND state='COMMITTED' ORDER BY created_seq DESC LIMIT 1",
            (kettle_id, calcine_lot),
        ).fetchone()
        if row is None:
            return None
        with conn:
            conn.execute("UPDATE calcine_batch_commits SET state='RETRACTED' WHERE commit_key=?", (row["commit_key"],))
        return self._to_commit(conn.execute("SELECT * FROM calcine_batch_commits WHERE commit_key=?", (row["commit_key"],)).fetchone())

    def list_active_commits(self, kettle_id: str, version_id: Optional[str] = None) -> list[BatchCommitRecord]:
        sql = "SELECT * FROM calcine_batch_commits WHERE kettle_id=? AND state='COMMITTED'" + (" AND version_id=?" if version_id else "") + " ORDER BY created_seq ASC"
        params = (kettle_id, version_id) if version_id else (kettle_id,)
        return [self._to_commit(r) for r in self._wal.connection.execute(sql, params).fetchall()]

    def get_checkpoint(self, kettle_id: str) -> KilnCheckpoint:
        r = self._wal.connection.execute("SELECT * FROM kiln_checkpoints WHERE kettle_id=?", (kettle_id,)).fetchone()
        if r is None:
            raise VersionNotFoundError(f"No checkpoint found for kettle {kettle_id}")
        return KilnCheckpoint(
            str(r["kettle_id"]), str(r["version_id"]), int(r["revision"]), int(r["step_count"]),
            Decimal(str(r["thermal_load_acc"])), Decimal(str(r["steam_target_bar"])), Decimal(str(r["purity_ema"])), str(r["digest"]),
        )

    def update_checkpoint_cas(
        self, kettle_id: str, version_id: str, expected_revision: int, step_count: int,
        thermal_load_acc: Decimal, steam_target_bar: Decimal, purity_ema: Decimal,
    ) -> KilnCheckpoint:
        """Compare-and-swap checkpoint update guarded by optimistic revision lock."""
        next_rev = expected_revision + 1
        digest = compute_checkpoint_digest([kettle_id, version_id, str(next_rev), str(step_count), str(steam_target_bar), str(purity_ema)])
        conn = self._wal.connection
        with conn:
            cur = conn.execute(
                "UPDATE kiln_checkpoints SET version_id=?, revision=?, step_count=?, thermal_load_acc=?, "
                "steam_target_bar=?, purity_ema=?, digest=? WHERE kettle_id=? AND revision=?",
                (version_id, next_rev, step_count, str(thermal_load_acc), str(steam_target_bar), str(purity_ema), digest, kettle_id, expected_revision),
            )
            if cur.rowcount != 1:
                raise OptimisticLockError(f"Checkpoint revision mismatch for {kettle_id}: expected {expected_revision}")
        return self.get_checkpoint(kettle_id)

    def record_quarantine_shard(self, shard: QuarantineShardRecord) -> QuarantineShardRecord:
        seq = self._wal.next_seq()
        conn = self._wal.connection
        with conn:
            conn.execute(
                "INSERT OR REPLACE INTO quarantine_shards VALUES (?,?,?,?,?,?,?,?,?)",
                (shard.quarantine_id, shard.calcine_lot, shard.kettle_id, shard.chamber_id, shard.version_id,
                 shard.reason, str(shard.anhydrite_pct), str(shard.weight_factor), seq),
            )
        return self._to_quarantine(conn.execute("SELECT * FROM quarantine_shards WHERE quarantine_id=?", (shard.quarantine_id,)).fetchone())

    def list_quarantines(self, kettle_id: str, calcine_lot: Optional[str] = None) -> list[QuarantineShardRecord]:
        sql = "SELECT * FROM quarantine_shards WHERE kettle_id=?" + (" AND calcine_lot=?" if calcine_lot else "") + " ORDER BY created_seq ASC"
        params = (kettle_id, calcine_lot) if calcine_lot else (kettle_id,)
        return [self._to_quarantine(r) for r in self._wal.connection.execute(sql, params).fetchall()]

    def save_thermal_accum_snapshot(self, snapshot: ThermalAccumSnapshot) -> ThermalAccumSnapshot:
        """Upsert the durable in-flight thermal accumulator snapshot for one kettle."""
        conn = self._wal.connection
        with conn:
            conn.execute(
                "INSERT OR REPLACE INTO thermal_accum_snapshots VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    snapshot.kettle_id, snapshot.version_id, snapshot.microbatch_steps,
                    snapshot.target_accum_steps, str(snapshot.accum_thermal_err),
                    str(snapshot.accum_purity_weighted), str(snapshot.accum_feed_weight),
                    json.dumps(list(snapshot.pending_lots), ensure_ascii=False),
                    snapshot.gap_cycles, str(snapshot.last_valid_feed_tph),
                    str(snapshot.current_feed_tph), snapshot.digest,
                ),
            )
        return snapshot

    def get_thermal_accum_snapshot(self, kettle_id: str) -> Optional[ThermalAccumSnapshot]:
        """Load the persisted accumulator snapshot for a kettle, if one exists."""
        row = self._wal.connection.execute(
            "SELECT * FROM thermal_accum_snapshots WHERE kettle_id=?", (kettle_id,)
        ).fetchone()
        if row is None:
            return None
        return ThermalAccumSnapshot(
            str(row["kettle_id"]), str(row["version_id"]), int(row["microbatch_steps"]),
            int(row["target_accum_steps"]), Decimal(str(row["accum_thermal_err"])),
            Decimal(str(row["accum_purity_weighted"])), Decimal(str(row["accum_feed_weight"])),
            tuple(json.loads(str(row["pending_lots"]))), int(row["gap_cycles"]),
            Decimal(str(row["last_valid_feed_tph"])), Decimal(str(row["current_feed_tph"])),
            str(row["digest"]),
        )

    def clear_thermal_accum_snapshot(self, kettle_id: str) -> None:
        """Remove the accumulator snapshot after its thermal load has been fully committed."""
        with self._wal.connection:
            self._wal.connection.execute(
                "DELETE FROM thermal_accum_snapshots WHERE kettle_id=?", (kettle_id,)
            )

    def record_steam_step(self, record: SteamStepRecord) -> SteamStepRecord:
        """Append an immutable steam pressure adjustment row to the durable step ledger."""
        conn = self._wal.connection
        with conn:
            conn.execute(
                "INSERT INTO steam_step_records VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    record.kettle_id, record.step_index, record.version_id, record.revision,
                    str(record.mean_thermal_err_pct), str(record.clipped_delta_bar),
                    str(record.decay_factor), str(record.previous_steam_bar), str(record.next_steam_bar),
                    str(record.updated_purity_ema),
                    json.dumps(list(record.pending_lots), ensure_ascii=False), record.trigger, record.digest,
                ),
            )
        return record

    def list_steam_steps(self, kettle_id: str) -> list[SteamStepRecord]:
        """Return the committed steam adjustment ledger for one kettle in step order."""
        rows = self._wal.connection.execute(
            "SELECT * FROM steam_step_records WHERE kettle_id=? ORDER BY step_index ASC", (kettle_id,)
        ).fetchall()
        return [
            SteamStepRecord(
                str(r["kettle_id"]), int(r["step_index"]), str(r["version_id"]), int(r["revision"]),
                Decimal(str(r["mean_thermal_err_pct"])), Decimal(str(r["clipped_delta_bar"])),
                Decimal(str(r["decay_factor"])), Decimal(str(r["previous_steam_bar"])),
                Decimal(str(r["next_steam_bar"])), Decimal(str(r["updated_purity_ema"])),
                tuple(json.loads(str(r["pending_lots"]))), str(r["trigger"]), str(r["digest"]),
            )
            for r in rows
        ]

    def commit_checkpoint_with_step(
        self,
        kettle_id: str,
        version_id: str,
        expected_revision: int,
        step_count: int,
        steam_target_bar: Decimal,
        purity_ema: Decimal,
        step_record: SteamStepRecord,
        snapshot: Optional[ThermalAccumSnapshot] = None,
    ) -> KilnCheckpoint:
        """Atomically CAS the checkpoint, append the step ledger row, and refresh the snapshot."""
        next_rev = expected_revision + 1
        digest = compute_checkpoint_digest(
            [kettle_id, version_id, str(next_rev), str(step_count), str(steam_target_bar), str(purity_ema)]
        )
        conn = self._wal.connection
        with conn:
            cur = conn.execute(
                "UPDATE kiln_checkpoints SET version_id=?, revision=?, step_count=?, thermal_load_acc='0', "
                "steam_target_bar=?, purity_ema=?, digest=? WHERE kettle_id=? AND revision=?",
                (version_id, next_rev, step_count, str(steam_target_bar), str(purity_ema), digest, kettle_id, expected_revision),
            )
            if cur.rowcount != 1:
                raise OptimisticLockError(f"Checkpoint revision mismatch for {kettle_id}: expected {expected_revision}")
            conn.execute(
                "INSERT INTO steam_step_records VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    step_record.kettle_id, step_record.step_index, step_record.version_id, next_rev,
                    str(step_record.mean_thermal_err_pct), str(step_record.clipped_delta_bar),
                    str(step_record.decay_factor), str(step_record.previous_steam_bar), str(step_record.next_steam_bar),
                    str(step_record.updated_purity_ema),
                    json.dumps(list(step_record.pending_lots), ensure_ascii=False), step_record.trigger,
                    step_record.digest,
                ),
            )
            conn.execute("DELETE FROM thermal_accum_snapshots WHERE kettle_id=?", (kettle_id,))
            if snapshot is not None:
                conn.execute(
                    "INSERT INTO thermal_accum_snapshots VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        snapshot.kettle_id, snapshot.version_id, snapshot.microbatch_steps,
                        snapshot.target_accum_steps, str(snapshot.accum_thermal_err),
                        str(snapshot.accum_purity_weighted), str(snapshot.accum_feed_weight),
                        json.dumps(list(snapshot.pending_lots), ensure_ascii=False),
                        snapshot.gap_cycles, str(snapshot.last_valid_feed_tph),
                        str(snapshot.current_feed_tph), snapshot.digest,
                    ),
                )
        return self.get_checkpoint(kettle_id)

    @staticmethod
    def _to_rule(row: sqlite3.Row) -> KilnRuleVersion:
        return KilnRuleVersion(
            str(row["version_id"]), str(row["kettle_id"]), float(row["target_temp_c"]), float(row["temp_span_c"]),
            float(row["target_airflow_kpa"]), float(row["airflow_span_kpa"]), float(row["base_steam_bar"]),
            float(row["drift_limit_pct"]), float(row["anhydrite_cap_pct"]), str(row["status"]), int(row["created_seq"]),
        )

    @staticmethod
    def _to_commit(r: sqlite3.Row) -> BatchCommitRecord:
        return BatchCommitRecord(
            str(r["commit_key"]), str(r["calcine_lot"]), str(r["kettle_id"]), str(r["version_id"]),
            str(r["payload_digest"]), Decimal(str(r["hemihydrate_pct"])), Decimal(str(r["anhydrite_pct"])),
            int(r["active_slots"]), str(r["state"]), int(r["created_seq"]),
        )

    @staticmethod
    def _to_quarantine(r: sqlite3.Row) -> QuarantineShardRecord:
        return QuarantineShardRecord(
            str(r["quarantine_id"]), str(r["calcine_lot"]), str(r["kettle_id"]), str(r["chamber_id"]),
            str(r["version_id"]), str(r["reason"]), Decimal(str(r["anhydrite_pct"])), Decimal(str(r["weight_factor"])), int(r["created_seq"]),
        )
