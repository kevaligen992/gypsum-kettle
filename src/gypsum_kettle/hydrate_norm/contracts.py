"""Public contracts for cross-batch gypsum hydrate normalization and mask alignment."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from decimal import Decimal
from typing import Any


class CalibrationVersionError(ValueError):
    """Raised when a chamber shard rule_version conflicts with calibration scale version."""


@dataclass(frozen=True)
class CalibrationScale:
    """Deterministic scaling parameters bound to a specific kettle rule version."""

    version_id: str
    temp_center_c: float = 155.0
    temp_scale_c: float = 6.0
    airflow_center_kpa: float = 22.0
    airflow_scale_kpa: float = 3.5
    water_center_pct: float = 6.21
    water_scale_pct: float = 0.45
    clamp_sigma: float = 5.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class AlignedChamberSample:
    """Normalized chamber reading with quantized exact purity and strict mask flag."""

    canonical_key: str
    calcine_lot: str
    kettle_id: str
    chamber_id: str
    probe_seq: int
    rule_version: str
    active: bool
    is_padding: bool
    is_choked: bool
    norm_temp_delta: float
    norm_airflow_delta: float
    norm_water_delta: float
    hemihydrate_est_pct: Decimal
    anhydrite_pct: Decimal
    feed_weight: Decimal
    steam_bar_est: Decimal = Decimal("0")

    def to_dict(self) -> dict[str, Any]:
        raw = asdict(self)
        return {k: (float(v) if isinstance(v, Decimal) else v) for k, v in raw.items()}


@dataclass(frozen=True)
class AlignedShardBatch:
    """Aligned chamber shard preserving strict zero-contribution for padded/choked slots."""

    shard_id: str
    calcine_lot: str
    kettle_id: str
    rule_version: str
    samples: tuple[AlignedChamberSample, ...]
    active_count: int
    padding_count: int
    choked_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "shard_id": self.shard_id,
            "calcine_lot": self.calcine_lot,
            "kettle_id": self.kettle_id,
            "rule_version": self.rule_version,
            "active_count": self.active_count,
            "padding_count": self.padding_count,
            "choked_count": self.choked_count,
            "samples": [s.to_dict() for s in self.samples],
        }
