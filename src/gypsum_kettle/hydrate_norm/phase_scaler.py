"""Internal numerical scaling kernel with shifted variance and zero-variance protection."""

from __future__ import annotations

from decimal import Decimal, ROUND_HALF_EVEN
import math
from typing import Iterable, Sequence

from gypsum_kettle.hydrate_norm.contracts import (
    AlignedChamberSample,
    AlignedShardBatch,
    CalibrationScale,
    CalibrationVersionError,
)
from gypsum_kettle.kiln_registry.contracts import KilnRuleVersion
from gypsum_kettle.stucco_feeder.contracts import ChamberShard, KettleProbeReading

PURITY_QUANT = Decimal("0.00000001")
WEIGHT_QUANT = Decimal("0.000001")
STEAM_QUANT = Decimal("0.000001")
SAFE_SCALE_FLOOR = 1e-6


def _clamp(value: float, limit: float) -> float:
    if value > limit:
        return limit
    if value < -limit:
        return -limit
    return value


def _safe_zscore(value: float, center: float, scale: float, clamp_sigma: float) -> float:
    """Compute bounded z-score guarded against zero-variance or degenerate scale."""
    if not math.isfinite(value) or not math.isfinite(center):
        return 0.0
    if not math.isfinite(scale) or abs(scale) < SAFE_SCALE_FLOOR:
        return 0.0
    return _clamp((value - center) / abs(scale), clamp_sigma)


def shifted_mean_std(values: Sequence[float]) -> tuple[float, float]:
    """Compute numerically stable shifted mean and population std with zero-variance guard."""
    clean = [v for v in values if math.isfinite(v)]
    if not clean:
        return 0.0, SAFE_SCALE_FLOOR
    anchor = clean[0]
    n = float(len(clean))
    shifted_sum = sum(v - anchor for v in clean)
    shifted_mean = shifted_sum / n
    mean_val = anchor + shifted_mean
    sq_sum = sum((v - anchor) ** 2 for v in clean)
    var = max(0.0, (sq_sum / n) - (shifted_mean * shifted_mean))
    return mean_val, math.sqrt(var)


def scale_from_rule(rule: KilnRuleVersion, clamp_sigma: float = 5.0) -> CalibrationScale:
    """Build deterministic CalibrationScale directly from a persisted KilnRuleVersion."""
    return CalibrationScale(
        version_id=rule.version_id,
        temp_center_c=rule.target_temp_c,
        temp_scale_c=max(abs(rule.temp_span_c), SAFE_SCALE_FLOOR),
        airflow_center_kpa=rule.target_airflow_kpa,
        airflow_scale_kpa=max(abs(rule.airflow_span_kpa), SAFE_SCALE_FLOOR),
        water_center_pct=6.21,
        water_scale_pct=0.45,
        clamp_sigma=max(abs(clamp_sigma), 1.0),
    )


def fit_scale_from_shards(shards: Iterable[ChamberShard], version_id: str, clamp_sigma: float = 5.0) -> CalibrationScale:
    """Fit reference scale from active, non-padded, non-choked readings using shifted variance."""
    temps: list[float] = []
    airs: list[float] = []
    waters: list[float] = []
    for shard in shards:
        for reading, is_valid in zip(shard.readings, shard.valid_mask):
            if is_valid and (not reading.is_padding) and (not reading.is_choked):
                temps.append(reading.bed_temp_c)
                airs.append(reading.airflow_kpa)
                waters.append(reading.crystal_water_pct)
    t_mean, t_std = shifted_mean_std(temps)
    a_mean, a_std = shifted_mean_std(airs)
    w_mean, w_std = shifted_mean_std(waters)
    return CalibrationScale(
        version_id=version_id,
        temp_center_c=t_mean if temps else 155.0,
        temp_scale_c=t_std if t_std >= SAFE_SCALE_FLOOR else SAFE_SCALE_FLOOR,
        airflow_center_kpa=a_mean if airs else 22.0,
        airflow_scale_kpa=a_std if a_std >= SAFE_SCALE_FLOOR else SAFE_SCALE_FLOOR,
        water_center_pct=w_mean if waters else 6.21,
        water_scale_pct=w_std if w_std >= SAFE_SCALE_FLOOR else SAFE_SCALE_FLOOR,
        clamp_sigma=clamp_sigma,
    )


def align_single_reading(
    reading: KettleProbeReading,
    is_valid: bool,
    scale: CalibrationScale,
) -> AlignedChamberSample:
    """Transform one probe reading into a quantized AlignedChamberSample with zero-contribution mask."""
    if (not is_valid) or reading.is_padding or reading.is_choked:
        return AlignedChamberSample(
            canonical_key=reading.canonical_key(),
            calcine_lot=reading.calcine_lot,
            kettle_id=reading.kettle_id,
            chamber_id=reading.chamber_id,
            probe_seq=reading.probe_seq,
            rule_version=scale.version_id,
            active=False,
            is_padding=reading.is_padding,
            is_choked=(not reading.is_padding) and (reading.is_choked or not is_valid),
            norm_temp_delta=0.0,
            norm_airflow_delta=0.0,
            norm_water_delta=0.0,
            hemihydrate_est_pct=Decimal("0"),
            anhydrite_pct=Decimal("0"),
            feed_weight=Decimal("0"),
            steam_bar_est=Decimal("0"),
        )

    z_temp = _safe_zscore(reading.bed_temp_c, scale.temp_center_c, scale.temp_scale_c, scale.clamp_sigma)
    z_air = _safe_zscore(reading.airflow_kpa, scale.airflow_center_kpa, scale.airflow_scale_kpa, scale.clamp_sigma)
    z_water = _safe_zscore(reading.crystal_water_pct, scale.water_center_pct, scale.water_scale_pct, scale.clamp_sigma)

    anhydrite_clamped = min(max(reading.anhydrite_pct, 0.0), 100.0)
    steam_clamped = max(reading.steam_bar, 0.0)
    temp_penalty = 1.15 * (1.0 - math.exp(-0.5 * z_temp * z_temp))
    air_penalty = 0.65 * (1.0 - math.exp(-0.5 * z_air * z_air))
    water_penalty = 2.40 * abs(z_water)
    purity_float = min(max(95.8 - anhydrite_clamped - water_penalty - temp_penalty - air_penalty, 0.0), 100.0)

    return AlignedChamberSample(
        canonical_key=reading.canonical_key(),
        calcine_lot=reading.calcine_lot,
        kettle_id=reading.kettle_id,
        chamber_id=reading.chamber_id,
        probe_seq=reading.probe_seq,
        rule_version=scale.version_id,
        active=True,
        is_padding=False,
        is_choked=False,
        norm_temp_delta=round(z_temp, 8),
        norm_airflow_delta=round(z_air, 8),
        norm_water_delta=round(z_water, 8),
        hemihydrate_est_pct=Decimal(f"{purity_float:.10f}").quantize(PURITY_QUANT, rounding=ROUND_HALF_EVEN),
        anhydrite_pct=Decimal(f"{anhydrite_clamped:.10f}").quantize(PURITY_QUANT, rounding=ROUND_HALF_EVEN),
        feed_weight=Decimal(f"{reading.feed_tph:.8f}").quantize(WEIGHT_QUANT, rounding=ROUND_HALF_EVEN),
        steam_bar_est=Decimal(f"{steam_clamped:.8f}").quantize(STEAM_QUANT, rounding=ROUND_HALF_EVEN),
    )


def align_chamber_shard(shard: ChamberShard, scale: CalibrationScale) -> AlignedShardBatch:
    """Align every slot in a chamber shard while checking rule_version consistency."""
    if shard.rule_version != scale.version_id:
        raise CalibrationVersionError(
            f"Shard {shard.shard_id} rule_version '{shard.rule_version}' != scale '{scale.version_id}'"
        )
    aligned = tuple(
        align_single_reading(reading, valid, scale)
        for reading, valid in zip(shard.readings, shard.valid_mask)
    )
    active_count = sum(1 for s in aligned if s.active)
    padding_count = sum(1 for s in aligned if s.is_padding)
    choked_count = sum(1 for s in aligned if s.is_choked)
    return AlignedShardBatch(
        shard_id=shard.shard_id,
        calcine_lot=shard.calcine_lot,
        kettle_id=shard.kettle_id,
        rule_version=scale.version_id,
        samples=aligned,
        active_count=active_count,
        padding_count=padding_count,
        choked_count=choked_count,
    )
