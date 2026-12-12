"""Internal exact-decimal thermal accumulator, clipping, and decay schedule kernel."""

from __future__ import annotations

from decimal import Decimal, ROUND_HALF_EVEN, localcontext
import hashlib
import math

from gypsum_kettle.calcine_merge.contracts import ReducedPurityReport
from gypsum_kettle.steam_scheduler.contracts import (
    ScheduleConfig,
    StaleVersionAccumError,
    SteamScheduleError,
    ThermalAccumState,
)

BAR_QUANT = Decimal("0.000001")
PCT_QUANT = Decimal("0.000001")


def compute_accum_snapshot_digest(state: ThermalAccumState) -> str:
    """Deterministic integrity digest over every durable field of an accumulator snapshot."""
    hasher = hashlib.sha256()
    hasher.update(
        "|".join(
            (
                state.kettle_id,
                state.rule_version,
                str(state.microbatch_steps),
                str(state.target_accum_steps),
                str(state.accum_thermal_err),
                str(state.accum_purity_weighted),
                str(state.accum_feed_weight),
                ",".join(state.pending_lots),
                str(state.gap_cycles),
                str(state.last_valid_feed_tph),
                str(state.current_feed_tph),
            )
        ).encode("utf-8")
    )
    return hasher.hexdigest()[:16]


def init_empty_accum(kettle_id: str, rule_version: str, target_accum_steps: int) -> ThermalAccumState:
    """Create a fresh thermal load accumulator bound to a single rule version."""
    return ThermalAccumState(
        kettle_id=kettle_id,
        rule_version=rule_version,
        microbatch_steps=0,
        target_accum_steps=max(1, target_accum_steps),
        accum_thermal_err=Decimal("0"),
        accum_purity_weighted=Decimal("0"),
        accum_feed_weight=Decimal("0"),
        pending_lots=(),
        gap_cycles=0,
        last_valid_feed_tph=Decimal("0"),
        current_feed_tph=Decimal("0"),
    )


def mark_gap_cycle(state: ThermalAccumState) -> ThermalAccumState:
    """Record a missing/empty report cycle without advancing feed baselines or thermal totals."""
    return ThermalAccumState(
        kettle_id=state.kettle_id,
        rule_version=state.rule_version,
        microbatch_steps=state.microbatch_steps,
        target_accum_steps=state.target_accum_steps,
        accum_thermal_err=state.accum_thermal_err,
        accum_purity_weighted=state.accum_purity_weighted,
        accum_feed_weight=state.accum_feed_weight,
        pending_lots=state.pending_lots,
        gap_cycles=state.gap_cycles + 1,
        last_valid_feed_tph=state.last_valid_feed_tph,
        current_feed_tph=state.current_feed_tph,
    )


def accumulate_report(
    state: ThermalAccumState,
    report: ReducedPurityReport,
    config: ScheduleConfig,
) -> ThermalAccumState:
    """Accumulate one microbatch purity report into exact weighted thermal load error."""
    if report.kettle_id != state.kettle_id:
        raise SteamScheduleError(f"Report kettle {report.kettle_id} != accumulator {state.kettle_id}")
    if report.rule_version != state.rule_version:
        raise StaleVersionAccumError(
            f"Version mismatch in thermal accumulator: state={state.rule_version}, report={report.rule_version}"
        )
    if report.active_count <= 0 or report.total_feed_tph <= Decimal("0"):
        return state

    with localcontext() as ctx:
        ctx.prec = 28
        err_pct = config.target_purity_pct - report.hemihydrate_pct
        new_err = state.accum_thermal_err + (err_pct * report.total_feed_tph)
        new_purity_w = state.accum_purity_weighted + (report.hemihydrate_pct * report.total_feed_tph)
        new_weight = state.accum_feed_weight + report.total_feed_tph

    # A valid report clears pending gaps. The pre-shock baseline is the previous valid cycle's
    # feed rate (retained on the first cycle as zero until a reference exists); current_feed_tph
    # always mirrors the just-observed rate for early-adjustment arbitration.
    previous_baseline = state.current_feed_tph
    return ThermalAccumState(
        kettle_id=state.kettle_id,
        rule_version=state.rule_version,
        microbatch_steps=state.microbatch_steps + 1,
        target_accum_steps=state.target_accum_steps,
        accum_thermal_err=new_err,
        accum_purity_weighted=new_purity_w,
        accum_feed_weight=new_weight,
        pending_lots=state.pending_lots + (report.calcine_lot,),
        gap_cycles=0,
        last_valid_feed_tph=previous_baseline,
        current_feed_tph=report.total_feed_tph,
    )


def compute_steam_adjustment(
    state: ThermalAccumState,
    current_steam_bar: Decimal,
    current_purity_ema: Decimal,
    step_index: int,
    config: ScheduleConfig,
) -> tuple[Decimal, Decimal, Decimal, bool, Decimal, Decimal, Decimal]:
    """Compute clipped, decay-scaled steam adjustment and updated purity EMA."""
    if state.accum_feed_weight <= Decimal("0"):
        raise SteamScheduleError("Cannot step steam pressure with zero accumulated feed weight")

    with localcontext() as ctx:
        ctx.prec = 28
        mean_err = (state.accum_thermal_err / state.accum_feed_weight).quantize(PCT_QUANT, rounding=ROUND_HALF_EVEN)
        observed_purity = (state.accum_purity_weighted / state.accum_feed_weight).quantize(
            PCT_QUANT, rounding=ROUND_HALF_EVEN
        )
        raw_delta = (mean_err * config.pressure_gain_per_pct).quantize(BAR_QUANT, rounding=ROUND_HALF_EVEN)

        max_step = abs(config.max_step_bar)
        was_clipped = False
        clipped_delta = raw_delta
        if raw_delta > max_step:
            clipped_delta = max_step
            was_clipped = True
        elif raw_delta < -max_step:
            clipped_delta = -max_step
            was_clipped = True

        decay_float = max(config.min_decay, math.exp(-config.decay_rate * max(0, step_index)))
        decay_factor = Decimal(f"{decay_float:.8f}").quantize(BAR_QUANT, rounding=ROUND_HALF_EVEN)
        effective_delta = (clipped_delta * decay_factor).quantize(BAR_QUANT, rounding=ROUND_HALF_EVEN)

        candidate_steam = current_steam_bar + effective_delta
        if candidate_steam < config.min_steam_bar:
            next_steam = config.min_steam_bar
        elif candidate_steam > config.max_steam_bar:
            next_steam = config.max_steam_bar
        else:
            next_steam = candidate_steam.quantize(BAR_QUANT, rounding=ROUND_HALF_EVEN)

        alpha = config.ema_alpha
        updated_ema = (alpha * observed_purity + (Decimal("1") - alpha) * current_purity_ema).quantize(
            PCT_QUANT, rounding=ROUND_HALF_EVEN
        )

    return mean_err, raw_delta, clipped_delta, was_clipped, decay_factor, next_steam, updated_ema
