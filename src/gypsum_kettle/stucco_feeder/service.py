"""Public service facade for intake, window slicing, and padded microbatch sharding."""

from __future__ import annotations

from collections import defaultdict
from typing import Iterable, Sequence

from gypsum_kettle.stucco_feeder.chamber_pack import pack_fixed_shard, slice_half_open_window
from gypsum_kettle.stucco_feeder.contracts import (
    ChamberShard,
    FeederWindowError,
    KettleProbeReading,
    WindowSliceResult,
)


class StuccoFeederService:
    """Ingests raw fluid-bed kettle samples into masked, window-aligned chamber shards."""

    def slice_window(
        self,
        readings: Iterable[KettleProbeReading],
        window_start_ms: int,
        window_end_ms: int,
    ) -> WindowSliceResult:
        """Apply strict half-open calcination window [window_start_ms, window_end_ms)."""
        return slice_half_open_window(readings, window_start_ms, window_end_ms)

    def build_microbatch_shards(
        self,
        readings: Sequence[KettleProbeReading],
        batch_size: int,
        window_start_ms: int = 0,
        window_end_ms: int = 10**13,
        pad_to_batch_size: bool = False,
        shard_prefix: str = "SHARD",
    ) -> list[ChamberShard]:
        """Slice in-window readings into microbatch shards with optional empty-slot padding."""
        if batch_size <= 0:
            raise FeederWindowError("batch_size must be positive")
        sliced = self.slice_window(readings, window_start_ms, window_end_ms)
        in_win = sliced.in_window
        if not in_win:
            return []
        shards: list[ChamberShard] = []
        for idx in range(0, len(in_win), batch_size):
            chunk = in_win[idx : idx + batch_size]
            width = batch_size if pad_to_batch_size else len(chunk)
            shards.append(
                pack_fixed_shard(
                    shard_id=f"{shard_prefix}-{idx // batch_size:04d}",
                    readings=chunk,
                    target_width=width,
                    window_start_ms=window_start_ms,
                    window_end_ms=window_end_ms,
                )
            )
        return shards

    def build_chamber_shards(
        self,
        readings: Sequence[KettleProbeReading],
        window_start_ms: int = 0,
        window_end_ms: int = 10**13,
        pad_width: int = 0,
    ) -> list[ChamberShard]:
        """Partition in-window samples by chamber_id with deterministic chamber key order."""
        sliced = self.slice_window(readings, window_start_ms, window_end_ms)
        grouped: dict[str, list[KettleProbeReading]] = defaultdict(list)
        for item in sliced.in_window:
            grouped[item.chamber_id].append(item)
        shards: list[ChamberShard] = []
        for chamber_id in sorted(grouped.keys()):
            bucket = grouped[chamber_id]
            width = max(len(bucket), pad_width)
            shards.append(
                pack_fixed_shard(
                    shard_id=f"CHAMBER-{chamber_id}",
                    readings=bucket,
                    target_width=width,
                    window_start_ms=window_start_ms,
                    window_end_ms=window_end_ms,
                )
            )
        return shards

    def parse_raw_payload(self, records: Sequence[dict[str, object]], default_version: str = "v1") -> list[KettleProbeReading]:
        """Convert JSON-like raw sensor dictionaries into typed KettleProbeReading records."""
        parsed: list[KettleProbeReading] = []
        for idx, raw in enumerate(records):
            parsed.append(
                KettleProbeReading(
                    probe_seq=int(raw.get("probe_seq", idx + 1)),  # type: ignore[arg-type]
                    calcine_lot=str(raw.get("calcine_lot", "LOT-001")),
                    kettle_id=str(raw.get("kettle_id", "KETTLE-01")),
                    chamber_id=str(raw.get("chamber_id", "CH-A1")),
                    event_ts_ms=int(raw.get("event_ts_ms", 1000 + idx)),  # type: ignore[arg-type]
                    bed_temp_c=float(raw.get("bed_temp_c", 155.0)),  # type: ignore[arg-type]
                    airflow_kpa=float(raw.get("airflow_kpa", 22.0)),  # type: ignore[arg-type]
                    crystal_water_pct=float(raw.get("crystal_water_pct", 6.21)),  # type: ignore[arg-type]
                    feed_tph=float(raw.get("feed_tph", 12.0)),  # type: ignore[arg-type]
                    steam_bar=float(raw.get("steam_bar", 4.2)),  # type: ignore[arg-type]
                    anhydrite_pct=float(raw.get("anhydrite_pct", 1.2)),  # type: ignore[arg-type]
                    is_padding=bool(raw.get("is_padding", False)),
                    is_choked=bool(raw.get("is_choked", False)),
                    rule_version=str(raw.get("rule_version", default_version)),
                )
            )
        return parsed
