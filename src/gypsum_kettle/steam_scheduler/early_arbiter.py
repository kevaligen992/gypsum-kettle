"""Internal early-adjustment arbitration kernel for wet-feed shocks vs. report gaps.

The system (not the caller) decides whether a steam pressure step may fire before the full
microbatch quota is collected. A wet-feed shock justifies an early step to protect bed
temperature control, but a pending missing report (gap) suppresses the step so blocked or
disordered telemetry cannot make the valve oscillate.

``ThermalAccumState.last_valid_feed_tph`` always holds the feed rate of the *previous* valid
(non-gap) cycle, i.e. the pre-shock baseline, while ``current_feed_tph`` mirrors the most recent
cycle. A gap cycle never advances either value, so the first valid report after a gap is still
compared against the last genuinely observed rate.
"""

from __future__ import annotations

from decimal import Decimal

from gypsum_kettle.steam_scheduler.contracts import (
    EarlyAdjustPolicy,
    EarlyAdjustVerdict,
    ThermalAccumState,
)

_RATIO_QUANT = Decimal("0.000001")


def adjudicate_early_adjust(
    state: ThermalAccumState,
    current_feed_tph: Decimal,
    policy: EarlyAdjustPolicy,
) -> EarlyAdjustVerdict:
    """Deterministically rule whether an early steam step is permitted right now."""
    steps = state.microbatch_steps
    target = max(1, state.target_accum_steps)
    threshold = abs(policy.feed_shock_ratio)

    def _verdict(allowed: bool, reason: str, trigger: str, ratio: Decimal) -> EarlyAdjustVerdict:
        return EarlyAdjustVerdict(
            kettle_id=state.kettle_id,
            allowed=allowed,
            reason=reason,
            trigger=trigger,
            feed_shock_ratio=threshold,
            observed_feed_ratio=ratio.quantize(_RATIO_QUANT),
            microbatch_steps=steps,
            target_accum_steps=target,
            gap_cycles=state.gap_cycles,
        )

    if not policy.enabled:
        return _verdict(False, "EARLY_ADJUST_DISABLED", "BLOCKED_POLICY_OFF", Decimal("0"))
    if state.accum_feed_weight <= Decimal("0"):
        return _verdict(False, "NO_ACCUMULATED_THERMAL_LOAD", "BLOCKED_EMPTY", Decimal("0"))
    if steps >= target:
        return _verdict(False, "FULL_QUOTA_ALREADY_READY", "BLOCKED_NOT_EARLY", Decimal("0"))
    if policy.require_no_pending_gap and state.gap_cycles > 0:
        return _verdict(False, "PENDING_REPORT_GAP_SUPPRESSES_EARLY_STEP", "BLOCKED_GAP", Decimal("0"))

    baseline = state.last_valid_feed_tph
    if baseline <= Decimal("0") or current_feed_tph <= Decimal("0"):
        # The first valid cycle only seeds the baseline; a shock needs a prior reference.
        return _verdict(False, "NO_BASELINE_FEED_FOR_SHOCK", "BLOCKED_NO_BASELINE", Decimal("0"))
    # Relative jump versus the previous valid cycle's feed rate. A material wet-feed surge
    # (or drop) unlocks an early pressure adjustment; routine fluctuation stays below it.
    shock = abs(current_feed_tph - baseline) / baseline
    if shock < threshold:
        return _verdict(False, "FEED_CHANGE_BELOW_SHOCK_THRESHOLD", "BLOCKED_STABLE", shock)
    return _verdict(True, "WET_FEED_SHOCK_EARLY_STEP_ALLOWED", "EARLY_WET_FEED_SHOCK", shock)
