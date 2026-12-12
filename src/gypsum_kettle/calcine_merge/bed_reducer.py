"""Internal exact-decimal canonical-sorted reducer kernel for calcine_merge."""

from __future__ import annotations

from decimal import Decimal, ROUND_HALF_EVEN, localcontext
import hashlib
from typing import Mapping, Optional, Sequence

from gypsum_kettle.calcine_merge.contracts import (
    ChamberPurityBreakdown,
    LotMismatchError,
    MergeCompatibilityError,
    PartialBedAggregate,
    ReducedPurityReport,
    VersionMismatchError,
)
from gypsum_kettle.hydrate_norm.contracts import AlignedChamberSample, AlignedShardBatch

DECIMAL_PREC = 28
VARIANCE_SHIFT = Decimal("90.0")
REPORT_QUANT = Decimal("0.0000000001")
FEED_QUANT = Decimal("0.000001")
STEAM_QUANT = Decimal("0.000001")


def _compute_digest(
    kettle_id: str, rule_version: str, keys: Sequence[str],
    weighted_purity: Decimal, weighted_anhydrite: Decimal, weighted_steam: Decimal, total_weight: Decimal,
) -> str:
    hasher = hashlib.sha256()
    hasher.update(f"{kettle_id}|{rule_version}|".encode("utf-8"))
    for key in keys:
        hasher.update(key.encode("utf-8"))
        hasher.update(b",")
    hasher.update(
        f"|{weighted_purity.normalize()}|{weighted_anhydrite.normalize()}|"
        f"{weighted_steam.normalize()}|{total_weight.normalize()}".encode("utf-8")
    )
    return hasher.hexdigest()[:20]


def reduce_aligned_batch(
    batch: AlignedShardBatch, chamber_weights: Optional[Mapping[str, Decimal]] = None,
) -> PartialBedAggregate:
    """Reduce a single AlignedShardBatch into an exact associative PartialBedAggregate."""
    active_samples = sorted(
        (s for s in batch.samples if s.active and s.feed_weight > Decimal("0")),
        key=lambda item: item.canonical_key,
    )
    with localcontext() as ctx:
        ctx.prec = DECIMAL_PREC
        w_purity, w_anhydrite, w_steam, w_shifted, w_shifted_sq, w_total = (Decimal("0"),) * 6
        keys: list[str] = []
        for sample in active_samples:
            factor = Decimal("1") if chamber_weights is None else chamber_weights.get(sample.chamber_id, Decimal("1"))
            if factor <= Decimal("0"):
                continue
            eff_w = sample.feed_weight * factor
            shifted = sample.hemihydrate_est_pct - VARIANCE_SHIFT
            w_purity += eff_w * sample.hemihydrate_est_pct
            w_anhydrite += eff_w * sample.anhydrite_pct
            w_steam += eff_w * sample.steam_bar_est
            w_shifted += eff_w * shifted
            w_shifted_sq += eff_w * shifted * shifted
            w_total += eff_w
            keys.append(sample.canonical_key)

    sorted_keys = tuple(sorted(keys))
    digest = _compute_digest(
        batch.kettle_id, batch.rule_version, sorted_keys, w_purity, w_anhydrite, w_steam, w_total
    )
    return PartialBedAggregate(
        batch.calcine_lot, batch.kettle_id, batch.rule_version, len(sorted_keys),
        batch.padding_count, batch.choked_count, w_purity, w_anhydrite, w_steam, w_shifted, w_shifted_sq,
        w_total, sorted_keys, digest,
    )


def merge_partial_sequence(partials: Sequence[PartialBedAggregate]) -> PartialBedAggregate:
    """Associatively merge a sequence of partial aggregates in O(N) without quadratic copies."""
    if not partials:
        raise MergeCompatibilityError("Cannot merge an empty sequence of partial aggregates")
    first = partials[0]
    w_purity, w_anhydrite, w_steam, w_shifted, w_shifted_sq, w_total = (Decimal("0"),) * 6
    active_count = padding_ignored = choked_ignored = 0
    all_keys: list[str] = []
    with localcontext() as ctx:
        ctx.prec = DECIMAL_PREC
        for item in partials:
            if item.rule_version != first.rule_version:
                raise VersionMismatchError(f"Cannot merge across versions: {first.rule_version} vs {item.rule_version}")
            if item.kettle_id != first.kettle_id:
                raise MergeCompatibilityError(f"Kettle mismatch: {first.kettle_id} vs {item.kettle_id}")
            if item.calcine_lot != first.calcine_lot:
                raise LotMismatchError(
                    f"Cannot merge partial aggregates across calcine lots: {first.calcine_lot} vs {item.calcine_lot} "
                    f"(kettle {first.kettle_id})"
                )
            w_purity += item.weighted_purity_num
            w_anhydrite += item.weighted_anhydrite_num
            w_steam += item.weighted_steam_num
            w_shifted += item.weighted_shifted_sum
            w_shifted_sq += item.weighted_shifted_sq_sum
            w_total += item.total_feed_weight
            active_count += item.active_count
            padding_ignored += item.padding_ignored
            choked_ignored += item.choked_ignored
            all_keys.extend(item.canonical_keys)
    merged_keys = tuple(sorted(all_keys))
    digest = _compute_digest(
        first.kettle_id, first.rule_version, merged_keys, w_purity, w_anhydrite, w_steam, w_total
    )
    return PartialBedAggregate(
        first.calcine_lot, first.kettle_id, first.rule_version, active_count, padding_ignored, choked_ignored,
        w_purity, w_anhydrite, w_steam, w_shifted, w_shifted_sq, w_total, merged_keys, digest,
    )


def merge_partial_aggregates(left: PartialBedAggregate, right: PartialBedAggregate) -> PartialBedAggregate:
    """Associatively merge two PartialBedAggregates while blocking cross-version pollution."""
    return merge_partial_sequence((left, right))


def finalize_partial_aggregate(
    agg: PartialBedAggregate, breakdowns: Sequence[ChamberPurityBreakdown] = (),
) -> ReducedPurityReport:
    """Finalize exact hemihydrate mean, anhydrite mean, and shifted std from aggregate."""
    if agg.total_feed_weight <= Decimal("0") or agg.active_count == 0:
        zero = Decimal("0").quantize(REPORT_QUANT)
        return ReducedPurityReport(
            agg.calcine_lot, agg.kettle_id, agg.rule_version, 0, agg.padding_ignored, agg.choked_ignored,
            zero, zero, zero, Decimal("0").quantize(FEED_QUANT), agg.digest, Decimal("0").quantize(STEAM_QUANT),
            tuple(breakdowns),
        )
    with localcontext() as ctx:
        ctx.prec = DECIMAL_PREC
        purity = (agg.weighted_purity_num / agg.total_feed_weight).quantize(REPORT_QUANT, rounding=ROUND_HALF_EVEN)
        anhydrite = (agg.weighted_anhydrite_num / agg.total_feed_weight).quantize(REPORT_QUANT, rounding=ROUND_HALF_EVEN)
        steam = (agg.weighted_steam_num / agg.total_feed_weight).quantize(STEAM_QUANT, rounding=ROUND_HALF_EVEN)
        mean_shifted = agg.weighted_shifted_sum / agg.total_feed_weight
        var_dec = (agg.weighted_shifted_sq_sum / agg.total_feed_weight) - (mean_shifted * mean_shifted)
        std_dec = Decimal("0").quantize(REPORT_QUANT) if var_dec <= Decimal("0") else var_dec.sqrt().quantize(REPORT_QUANT, rounding=ROUND_HALF_EVEN)
        feed_tph = agg.total_feed_weight.quantize(FEED_QUANT, rounding=ROUND_HALF_EVEN)
    return ReducedPurityReport(
        agg.calcine_lot, agg.kettle_id, agg.rule_version, agg.active_count, agg.padding_ignored,
        agg.choked_ignored, purity, anhydrite, std_dec, feed_tph, agg.digest, steam, tuple(breakdowns),
    )


def compute_chamber_breakdowns(samples: Sequence[AlignedChamberSample]) -> tuple[ChamberPurityBreakdown, ...]:
    """Compute per-chamber exact weighted purity and anhydrite breakdown in sorted order."""
    grouped: dict[str, list[AlignedChamberSample]] = {}
    for item in samples:
        if item.active and item.feed_weight > Decimal("0"):
            grouped.setdefault(item.chamber_id, []).append(item)
    result: list[ChamberPurityBreakdown] = []
    with localcontext() as ctx:
        ctx.prec = DECIMAL_PREC
        for chamber_id in sorted(grouped.keys()):
            bucket = sorted(grouped[chamber_id], key=lambda s: s.canonical_key)
            w_sum = sum((s.feed_weight for s in bucket), Decimal("0"))
            p_num = sum((s.feed_weight * s.hemihydrate_est_pct for s in bucket), Decimal("0"))
            a_num = sum((s.feed_weight * s.anhydrite_pct for s in bucket), Decimal("0"))
            result.append(ChamberPurityBreakdown(
                chamber_id, len(bucket),
                (p_num / w_sum).quantize(REPORT_QUANT, rounding=ROUND_HALF_EVEN),
                (a_num / w_sum).quantize(REPORT_QUANT, rounding=ROUND_HALF_EVEN),
                w_sum.quantize(FEED_QUANT, rounding=ROUND_HALF_EVEN),
            ))
    return tuple(result)
