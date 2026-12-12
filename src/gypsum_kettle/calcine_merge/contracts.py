"""Public contracts for deterministic multi-shard hemihydrate purity reduction."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from decimal import Decimal
from typing import Any


class MergeCompatibilityError(ValueError):
    """Raised when incompatible partial bed aggregates cannot be merged."""


class VersionMismatchError(MergeCompatibilityError):
    """Raised when partial aggregates from different rule versions are combined."""


class LotMismatchError(MergeCompatibilityError):
    """Raised when partial aggregates carrying different calcine_lot ids are combined."""


def _export_dict(obj: Any) -> dict[str, Any]:
    raw = asdict(obj)
    return {k: (float(v) if isinstance(v, Decimal) else v) for k, v in raw.items()}


@dataclass(frozen=True)
class PartialBedAggregate:
    """Associative, commutative exact-decimal partial reduction across chamber slots."""

    calcine_lot: str
    kettle_id: str
    rule_version: str
    active_count: int
    padding_ignored: int
    choked_ignored: int
    weighted_purity_num: Decimal
    weighted_anhydrite_num: Decimal
    weighted_steam_num: Decimal
    weighted_shifted_sum: Decimal
    weighted_shifted_sq_sum: Decimal
    total_feed_weight: Decimal
    canonical_keys: tuple[str, ...]
    digest: str

    def to_dict(self) -> dict[str, Any]:
        return _export_dict(self)


@dataclass(frozen=True)
class ChamberPurityBreakdown:
    """Per-chamber reduced purity and anhydrite metrics for warden inspection."""

    chamber_id: str
    active_count: int
    hemihydrate_pct: Decimal
    anhydrite_pct: Decimal
    total_feed_tph: Decimal

    def to_dict(self) -> dict[str, Any]:
        return _export_dict(self)


@dataclass(frozen=True)
class ReducedPurityReport:
    """Finalized lot-level purity report invariant to batching, order, and padding."""

    calcine_lot: str
    kettle_id: str
    rule_version: str
    active_count: int
    padding_ignored: int
    choked_ignored: int
    hemihydrate_pct: Decimal
    anhydrite_pct: Decimal
    purity_std_pct: Decimal
    total_feed_tph: Decimal
    canonical_digest: str
    steam_bar: Decimal = Decimal("0")
    chamber_breakdowns: tuple[ChamberPurityBreakdown, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "calcine_lot": self.calcine_lot,
            "kettle_id": self.kettle_id,
            "rule_version": self.rule_version,
            "active_count": self.active_count,
            "padding_ignored": self.padding_ignored,
            "choked_ignored": self.choked_ignored,
            "hemihydrate_pct": float(self.hemihydrate_pct),
            "anhydrite_pct": float(self.anhydrite_pct),
            "purity_std_pct": float(self.purity_std_pct),
            "total_feed_tph": float(self.total_feed_tph),
            "steam_bar": float(self.steam_bar),
            "canonical_digest": self.canonical_digest,
            "chamber_breakdowns": [c.to_dict() for c in self.chamber_breakdowns],
        }
