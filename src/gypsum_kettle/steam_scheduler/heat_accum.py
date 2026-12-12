"""Internal exact-decimal thermal accumulator, clipping, and decay schedule kernel."""

from __future__ import annotations

from decimal import Decimal, ROUND_HALF_EVEN, localcontext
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

    return ThermalAccumState(
        kettle_id=state.kettle_id,
        rule_version=state.rule_version,
        microbatch_steps=state.microbatch_steps + 1,
        target_accum_steps=state.target_accum_steps,
        accum_thermal_err=new_err,
        accum_purity_weighted=new_purity_w,
        accum_feed_weight=new_weight,
        pending_lots=state.pending_lots + (report.calcine_lot,),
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
