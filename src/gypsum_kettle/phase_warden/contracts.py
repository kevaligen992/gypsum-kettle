"""Public contracts for batch drift gating, overburn quarantine, and late retractions."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from decimal import Decimal
from typing import Any


class PhaseWardenError(ValueError):
    """Base error raised by phase warden safety gates."""


class StaleVersionRejectedError(PhaseWardenError):
    """Raised when a report carrying an inactive rule version attempts to pass the gate."""


def _export(obj: Any) -> dict[str, Any]:
    raw = asdict(obj)
    return {k: (float(v) if isinstance(v, Decimal) else v) for k, v in raw.items()}


@dataclass(frozen=True)
class DriftEvaluation:
    """Outcome of overburn chamber inspection and batch-to-batch purity drift gating."""

    calcine_lot: str
    kettle_id: str
    rule_version: str
    baseline_purity_pct: Decimal
    pre_quarantine_purity_pct: Decimal
    effective_purity_pct: Decimal
    effective_anhydrite_pct: Decimal
    drift_pct: Decimal
    drift_limit_pct: Decimal
    passed: bool
    action: str
    quarantined_chambers: tuple[str, ...]
    chamber_weights: dict[str, Decimal]
    commit_created: bool

    def to_dict(self) -> dict[str, Any]:
        raw = _export(self)
        raw["chamber_weights"] = {k: float(v) for k, v in self.chamber_weights.items()}
        return raw


@dataclass(frozen=True)
class RetractionOutcome:
    """Result of retracting a late-invalidated calcination lot and restoring checkpoint EMA."""

    calcine_lot: str
    kettle_id: str
    retracted_commit_key: str
    remaining_active_lots: int
    restored_purity_ema: Decimal
    restored_revision: int
    status: str

    def to_dict(self) -> dict[str, Any]:
        return _export(self)


@dataclass(frozen=True)
class RollbackGuardResult:
    """Summary of atomic version rollback paired with dirty microbatch accumulator isolation."""

    kettle_id: str
    previous_version_id: str
    active_version_id: str
    flushed_dirty_steps: int
    checkpoint_revision: int
    checkpoint_digest: str

    def to_dict(self) -> dict[str, Any]:
        return _export(self)
