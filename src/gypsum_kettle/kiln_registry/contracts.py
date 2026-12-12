"""Public data contracts and errors for the kiln registry ledger."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from decimal import Decimal
from typing import Any


class RegistryError(Exception):
    """Base error raised by kiln registry operations."""


class IdempotencyConflictError(RegistryError):
    """Raised when a duplicate commit_key carries a conflicting payload digest."""


class OptimisticLockError(RegistryError):
    """Raised when a checkpoint update supplies a stale revision number."""


class VersionNotFoundError(RegistryError):
    """Raised when a requested kettle parameter version does not exist."""


@dataclass(frozen=True)
class _LedgerModel:
    def to_dict(self) -> dict[str, Any]:
        return {k: (float(v) if isinstance(v, Decimal) else v) for k, v in asdict(self).items()}


@dataclass(frozen=True)
class KilnRuleVersion(_LedgerModel):
    """Versioned calibration and threshold rule for a fluid-bed gypsum kettle."""

    version_id: str
    kettle_id: str
    target_temp_c: float = 155.0
    temp_span_c: float = 6.0
    target_airflow_kpa: float = 22.0
    airflow_span_kpa: float = 3.5
    base_steam_bar: float = 4.2
    drift_limit_pct: float = 1.8
    anhydrite_cap_pct: float = 3.5
    status: str = "ACTIVE"
    created_seq: int = 0


@dataclass(frozen=True)
class BatchCommitRecord(_LedgerModel):
    """Idempotent calcination lot commit record persisted in the ledger."""

    commit_key: str
    calcine_lot: str
    kettle_id: str
    version_id: str
    payload_digest: str
    hemihydrate_pct: Decimal
    anhydrite_pct: Decimal
    active_slots: int
    state: str = "COMMITTED"
    created_seq: int = 0


@dataclass(frozen=True)
class KilnCheckpoint(_LedgerModel):
    """Optimistically locked kettle checkpoint binding active version and steam target."""

    kettle_id: str
    version_id: str
    revision: int
    step_count: int
    thermal_load_acc: Decimal
    steam_target_bar: Decimal
    purity_ema: Decimal
    digest: str


@dataclass(frozen=True)
class QuarantineShardRecord(_LedgerModel):
    """Audit record for an overburned chamber shard placed under quarantine."""

    quarantine_id: str
    calcine_lot: str
    kettle_id: str
    chamber_id: str
    version_id: str
    reason: str
    anhydrite_pct: Decimal
    weight_factor: Decimal
    created_seq: int = 0


@dataclass(frozen=True)
class SteamStepRecord(_LedgerModel):
    """Immutable audit row for one committed steam pressure adjustment decision."""

    kettle_id: str
    step_index: int
    version_id: str
    revision: int
    mean_thermal_err_pct: Decimal
    clipped_delta_bar: Decimal
    decay_factor: Decimal
    previous_steam_bar: Decimal
    next_steam_bar: Decimal
    updated_purity_ema: Decimal
    pending_lots: tuple[str, ...]
    trigger: str
    digest: str

    def to_dict(self) -> dict[str, Any]:
        data = super().to_dict()
        data["pending_lots"] = list(self.pending_lots)
        return data


@dataclass(frozen=True)
class ThermalAccumSnapshot(_LedgerModel):
    """Durable, version-bound snapshot of an in-flight microbatch thermal accumulator."""

    kettle_id: str
    version_id: str
    microbatch_steps: int
    target_accum_steps: int
    accum_thermal_err: Decimal
    accum_purity_weighted: Decimal
    accum_feed_weight: Decimal
    pending_lots: tuple[str, ...]
    gap_cycles: int
    last_valid_feed_tph: Decimal
    current_feed_tph: Decimal
    digest: str

    def to_dict(self) -> dict[str, Any]:
        data = super().to_dict()
        data["pending_lots"] = list(self.pending_lots)
        return data
