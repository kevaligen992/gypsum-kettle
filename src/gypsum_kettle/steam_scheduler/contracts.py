"""Public contracts for thermal load microbatch accumulation and steam pressure scheduling."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from decimal import Decimal
from typing import Any


class SteamScheduleError(ValueError):
    """Base error raised by calcination steam scheduling."""


class StaleVersionAccumError(SteamScheduleError):
    """Raised when microbatch accumulation or step uses a superseded or rolled-back version."""


class EarlyAdjustBlockedError(SteamScheduleError):
    """Raised when an early steam adjustment is requested but the system policy denies it."""


def _export(obj: Any) -> dict[str, Any]:
    raw = asdict(obj)
    return {k: (float(v) if isinstance(v, Decimal) else v) for k, v in raw.items()}


@dataclass(frozen=True)
class EarlyAdjustPolicy:
    """System-arbitrated rules deciding when an early (pre-accumulation) steam step is allowed.

    A wet-feed shock (relative feed rate jump beyond ``feed_shock_ratio``) justifies adjusting
    before the full microbatch quota is collected, but only when no report gap (missing report)
    is still pending, so blocked telemetry can never make the valve oscillate.
    """

    enabled: bool = True
    feed_shock_ratio: Decimal = Decimal("0.25")
    require_no_pending_gap: bool = True


@dataclass(frozen=True)
class EarlyAdjustVerdict:
    """Deterministic adjudication outcome for a request to adjust steam pressure early."""

    kettle_id: str
    allowed: bool
    reason: str
    trigger: str
    feed_shock_ratio: Decimal
    observed_feed_ratio: Decimal
    microbatch_steps: int
    target_accum_steps: int
    gap_cycles: int

    def to_dict(self) -> dict[str, Any]:
        return _export(self)


@dataclass(frozen=True)
class ScheduleConfig:
    """Parameters governing microbatch accumulation, clipping, and steam decay."""

    target_accum_steps: int = 2
    target_purity_pct: Decimal = Decimal("94.500000")
    pressure_gain_per_pct: Decimal = Decimal("0.18")
    max_step_bar: Decimal = Decimal("0.35")
    decay_rate: float = 0.08
    min_decay: float = 0.25
    min_steam_bar: Decimal = Decimal("2.50")
    max_steam_bar: Decimal = Decimal("6.80")
    ema_alpha: Decimal = Decimal("0.30")
    early_adjust_policy: EarlyAdjustPolicy = EarlyAdjustPolicy()


@dataclass(frozen=True)
class ThermalAccumState:
    """In-flight microbatch thermal load accumulator bound to one active rule version."""

    kettle_id: str
    rule_version: str
    microbatch_steps: int
    target_accum_steps: int
    accum_thermal_err: Decimal
    accum_purity_weighted: Decimal
    accum_feed_weight: Decimal
    pending_lots: tuple[str, ...]
    gap_cycles: int = 0
    last_valid_feed_tph: Decimal = Decimal("0")
    current_feed_tph: Decimal = Decimal("0")

    @property
    def is_ready(self) -> bool:
        return self.microbatch_steps >= self.target_accum_steps and self.accum_feed_weight > Decimal("0")

    def to_dict(self) -> dict[str, Any]:
        return _export(self)


@dataclass(frozen=True)
class SteamStepDecision:
    """Auditable steam pressure step decision committed through optimistic checkpoint CAS."""

    kettle_id: str
    rule_version: str
    revision: int
    step_index: int
    mean_thermal_err_pct: Decimal
    raw_delta_bar: Decimal
    clipped_delta_bar: Decimal
    was_clipped: bool
    decay_factor: Decimal
    previous_steam_bar: Decimal
    next_steam_bar: Decimal
    updated_purity_ema: Decimal
    checkpoint_digest: str
    trigger: str = "FULL_ACCUM"
    pending_lots: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        data = _export(self)
        data["pending_lots"] = list(self.pending_lots)
        return data
