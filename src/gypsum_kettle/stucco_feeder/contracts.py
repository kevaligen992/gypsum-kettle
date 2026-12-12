"""Public contracts for fluid-bed kettle chamber probe readings and padded shards."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


class FeederWindowError(ValueError):
    """Raised when calcination window boundaries or shard widths are invalid."""


@dataclass(frozen=True)
class KettleProbeReading:
    """Single sensor probe sample from a fluid-bed gypsum calcining chamber."""

    probe_seq: int
    calcine_lot: str
    kettle_id: str
    chamber_id: str
    event_ts_ms: int
    bed_temp_c: float
    airflow_kpa: float
    crystal_water_pct: float
    feed_tph: float
    steam_bar: float
    anhydrite_pct: float = 1.2
    is_padding: bool = False
    is_choked: bool = False
    rule_version: str = "v1"

    def canonical_key(self) -> str:
        """Return deterministic canonical ordering key for this chamber sample."""
        return f"{self.kettle_id}:{self.chamber_id}:{self.probe_seq:08d}"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ChamberShard:
    """Fixed-width or variable-width chamber microbatch with explicit valid slot mask."""

    shard_id: str
    calcine_lot: str
    kettle_id: str
    window_start_ms: int
    window_end_ms: int
    rule_version: str
    readings: tuple[KettleProbeReading, ...]
    valid_mask: tuple[bool, ...]
    padded_slots: int
    active_slots: int
    choked_slots: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "shard_id": self.shard_id,
            "calcine_lot": self.calcine_lot,
            "kettle_id": self.kettle_id,
            "window_start_ms": self.window_start_ms,
            "window_end_ms": self.window_end_ms,
            "rule_version": self.rule_version,
            "padded_slots": self.padded_slots,
            "active_slots": self.active_slots,
            "choked_slots": self.choked_slots,
            "readings": [r.to_dict() for r in self.readings],
            "valid_mask": list(self.valid_mask),
        }


@dataclass(frozen=True)
class WindowSliceResult:
    """Output of half-open calcination window slicing [window_start_ms, window_end_ms)."""

    window_start_ms: int
    window_end_ms: int
    in_window: tuple[KettleProbeReading, ...]
    before_window: tuple[KettleProbeReading, ...]
    after_or_at_cutoff: tuple[KettleProbeReading, ...]
