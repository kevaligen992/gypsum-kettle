"""Internal chamber packing, sentinel detection, padding mask, and window slicing kernel."""

from __future__ import annotations

from dataclasses import replace
import math
from typing import Iterable, Sequence

from gypsum_kettle.stucco_feeder.contracts import (
    ChamberShard,
    FeederWindowError,
    KettleProbeReading,
    WindowSliceResult,
)

CHOKED_SENTINEL_FLOOR = -900.0


def detect_choked_chute(reading: KettleProbeReading) -> bool:
    """Return True if a reading carries choked feed-chute sentinel or non-finite values."""
    if reading.is_padding:
        return False
    if reading.is_choked:
        return True
    nums = (reading.bed_temp_c, reading.airflow_kpa, reading.crystal_water_pct, reading.feed_tph, reading.steam_bar, reading.anhydrite_pct)
    if any(not math.isfinite(val) for val in nums):
        return True
    if reading.bed_temp_c <= CHOKED_SENTINEL_FLOOR or reading.airflow_kpa <= CHOKED_SENTINEL_FLOOR:
        return True
    return reading.crystal_water_pct < 0.0 or reading.feed_tph <= 0.0 or reading.anhydrite_pct < 0.0


def sanitize_probe_reading(reading: KettleProbeReading) -> KettleProbeReading:
    """Return a reading with choked-chute detection applied immutably."""
    if reading.is_padding:
        return reading
    choked = detect_choked_chute(reading)
    return reading if choked == reading.is_choked else replace(reading, is_choked=True)


def make_padding_slot(
    calcine_lot: str, kettle_id: str, rule_version: str, pad_index: int, window_start_ms: int,
) -> KettleProbeReading:
    """Create an explicit empty feed-chute padding slot with zero physical contribution."""
    return KettleProbeReading(
        -1000 - pad_index, calcine_lot, kettle_id, f"PAD-{pad_index:03d}", window_start_ms,
        -999.0, -999.0, 0.0, 0.0, 0.0, 0.0, True, False, rule_version,
    )


def slice_half_open_window(
    readings: Iterable[KettleProbeReading], window_start_ms: int, window_end_ms: int,
) -> WindowSliceResult:
    """Partition readings by strict half-open interval [window_start_ms, window_end_ms)."""
    if window_end_ms <= window_start_ms:
        raise FeederWindowError(f"Invalid calcination window [{window_start_ms}, {window_end_ms})")
    in_win: list[KettleProbeReading] = []
    before: list[KettleProbeReading] = []
    after: list[KettleProbeReading] = []
    for item in readings:
        if item.event_ts_ms < window_start_ms:
            before.append(item)
        elif item.event_ts_ms >= window_end_ms:
            after.append(item)
        else:
            in_win.append(item)
    return WindowSliceResult(window_start_ms, window_end_ms, tuple(in_win), tuple(before), tuple(after))


def pack_fixed_shard(
    shard_id: str, readings: Sequence[KettleProbeReading], target_width: int,
    window_start_ms: int, window_end_ms: int,
    default_lot: str = "LOT-EMPTY", default_kettle: str = "KETTLE-01", default_version: str = "v1",
) -> ChamberShard:
    """Pack readings into a shard padded to target_width with explicit boolean valid_mask."""
    if target_width < 0:
        raise FeederWindowError("target_width must be non-negative")
    sanitized = [sanitize_probe_reading(r) for r in readings]
    lot = sanitized[0].calcine_lot if sanitized else default_lot
    kettle = sanitized[0].kettle_id if sanitized else default_kettle
    version = sanitized[0].rule_version if sanitized else default_version

    padded_list = list(sanitized)
    for idx in range(max(0, target_width - len(sanitized))):
        padded_list.append(make_padding_slot(lot, kettle, version, idx, window_start_ms))

    mask = tuple((not r.is_padding) and (not r.is_choked) for r in padded_list)
    padded_slots = sum(1 for r in padded_list if r.is_padding)
    choked_slots = sum(1 for r in padded_list if (not r.is_padding) and r.is_choked)
    return ChamberShard(
        shard_id, lot, kettle, window_start_ms, window_end_ms, version,
        tuple(padded_list), mask, padded_slots, sum(1 for f in mask if f), choked_slots,
    )
