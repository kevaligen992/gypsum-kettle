"""Internal SQLite WAL schema and atomic transaction helper for kiln_registry."""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path
from typing import Iterable

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS kiln_rule_versions (
    version_id TEXT NOT NULL, kettle_id TEXT NOT NULL,
    target_temp_c REAL NOT NULL, temp_span_c REAL NOT NULL,
    target_airflow_kpa REAL NOT NULL, airflow_span_kpa REAL NOT NULL,
    base_steam_bar REAL NOT NULL, drift_limit_pct REAL NOT NULL,
    anhydrite_cap_pct REAL NOT NULL, status TEXT NOT NULL, created_seq INTEGER NOT NULL,
    PRIMARY KEY (version_id, kettle_id)
);
CREATE INDEX IF NOT EXISTS idx_rule_kettle_status ON kiln_rule_versions(kettle_id, status);
CREATE TABLE IF NOT EXISTS calcine_batch_commits (
    commit_key TEXT PRIMARY KEY, calcine_lot TEXT NOT NULL, kettle_id TEXT NOT NULL,
    version_id TEXT NOT NULL, payload_digest TEXT NOT NULL,
    hemihydrate_pct TEXT NOT NULL, anhydrite_pct TEXT NOT NULL,
    active_slots INTEGER NOT NULL, state TEXT NOT NULL, created_seq INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_commits_kettle_lot ON calcine_batch_commits(kettle_id, calcine_lot, state);
CREATE TABLE IF NOT EXISTS kiln_checkpoints (
    kettle_id TEXT PRIMARY KEY, version_id TEXT NOT NULL, revision INTEGER NOT NULL,
    step_count INTEGER NOT NULL, thermal_load_acc TEXT NOT NULL,
    steam_target_bar TEXT NOT NULL, purity_ema TEXT NOT NULL, digest TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS quarantine_shards (
    quarantine_id TEXT PRIMARY KEY, calcine_lot TEXT NOT NULL, kettle_id TEXT NOT NULL,
    chamber_id TEXT NOT NULL, version_id TEXT NOT NULL, reason TEXT NOT NULL,
    anhydrite_pct TEXT NOT NULL, weight_factor TEXT NOT NULL, created_seq INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_quarantine_kettle_lot ON quarantine_shards(kettle_id, calcine_lot);
CREATE TABLE IF NOT EXISTS thermal_accum_snapshots (
    kettle_id TEXT PRIMARY KEY, version_id TEXT NOT NULL, microbatch_steps INTEGER NOT NULL,
    target_accum_steps INTEGER NOT NULL, accum_thermal_err TEXT NOT NULL,
    accum_purity_weighted TEXT NOT NULL, accum_feed_weight TEXT NOT NULL,
    pending_lots TEXT NOT NULL, gap_cycles INTEGER NOT NULL, last_valid_feed_tph TEXT NOT NULL,
    current_feed_tph TEXT NOT NULL, digest TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS steam_step_records (
    kettle_id TEXT NOT NULL, step_index INTEGER NOT NULL, version_id TEXT NOT NULL,
    revision INTEGER NOT NULL, mean_thermal_err_pct TEXT NOT NULL, clipped_delta_bar TEXT NOT NULL,
    decay_factor TEXT NOT NULL, previous_steam_bar TEXT NOT NULL, next_steam_bar TEXT NOT NULL,
    updated_purity_ema TEXT NOT NULL, pending_lots TEXT NOT NULL, trigger TEXT NOT NULL,
    digest TEXT NOT NULL, PRIMARY KEY (kettle_id, step_index)
);
CREATE INDEX IF NOT EXISTS idx_steam_steps_kettle ON steam_step_records(kettle_id, step_index);
"""


class KilnWalConnection:
    """Manages SQLite WAL connection lifecycle and sequence counters."""

    def __init__(self, db_path: str = ":memory:") -> None:
        self.db_path = db_path
        if db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        if db_path != ":memory:":
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._conn.execute("PRAGMA foreign_keys=ON;")
        with self._conn:
            self._conn.executescript(SCHEMA_SQL)
        self._seq_counter = self._load_max_seq()

    def _load_max_seq(self) -> int:
        highest = 0
        for table in ("kiln_rule_versions", "calcine_batch_commits", "quarantine_shards"):
            row = self._conn.execute(f"SELECT COALESCE(MAX(created_seq), 0) AS mx FROM {table}").fetchone()
            if row is not None and int(row["mx"]) > highest:
                highest = int(row["mx"])
        return highest

    def next_seq(self) -> int:
        self._seq_counter += 1
        return self._seq_counter

    @property
    def connection(self) -> sqlite3.Connection:
        return self._conn

    def journal_mode(self) -> str:
        row = self._conn.execute("PRAGMA journal_mode;").fetchone()
        return str(row[0]).lower() if row is not None else "unknown"

    def close(self) -> None:
        self._conn.close()


def compute_checkpoint_digest(parts: Iterable[str]) -> str:
    """Compute a deterministic SHA-256 digest over ordered checkpoint tokens."""
    hasher = hashlib.sha256()
    for token in parts:
        hasher.update(token.encode("utf-8"))
        hasher.update(b"|")
    return hasher.hexdigest()[:16]
