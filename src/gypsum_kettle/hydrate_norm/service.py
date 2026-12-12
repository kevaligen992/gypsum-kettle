"""Public service facade for gypsum hydrate cross-batch calibration and alignment."""

from __future__ import annotations

from typing import Iterable, Sequence

from gypsum_kettle.hydrate_norm.contracts import AlignedShardBatch, CalibrationScale
from gypsum_kettle.hydrate_norm.phase_scaler import (
    align_chamber_shard,
    fit_scale_from_shards,
    scale_from_rule,
)
from gypsum_kettle.kiln_registry.contracts import KilnRuleVersion
from gypsum_kettle.stucco_feeder.contracts import ChamberShard


class HydrateNormService:
    """Normalizes chamber shards with rule-bound scaling and strict zero-contribution masks."""

    def build_scale_from_rule(self, rule: KilnRuleVersion, clamp_sigma: float = 5.0) -> CalibrationScale:
        """Create deterministic CalibrationScale bound to the active kettle rule."""
        return scale_from_rule(rule, clamp_sigma=clamp_sigma)

    def fit_reference_scale(
        self,
        shards: Iterable[ChamberShard],
        version_id: str,
        clamp_sigma: float = 5.0,
    ) -> CalibrationScale:
        """Fit a fallback calibration scale from clean active chamber readings."""
        return fit_scale_from_shards(shards, version_id=version_id, clamp_sigma=clamp_sigma)

    def align_shard(self, shard: ChamberShard, scale: CalibrationScale) -> AlignedShardBatch:
        """Align one ChamberShard under the specified CalibrationScale."""
        return align_chamber_shard(shard, scale)

    def align_shards(
        self,
        shards: Sequence[ChamberShard],
        scale: CalibrationScale,
    ) -> list[AlignedShardBatch]:
        """Align a sequence of chamber shards independently under the same rule scale."""
        return [align_chamber_shard(shard, scale) for shard in shards]

    def summarize_mask_coverage(self, batches: Sequence[AlignedShardBatch]) -> dict[str, int | float]:
        """Compute active, padding, and choked slot counts across aligned shards."""
        active = sum(b.active_count for b in batches)
        padding = sum(b.padding_count for b in batches)
        choked = sum(b.choked_count for b in batches)
        total = active + padding + choked
        active_ratio = (active / total) if total > 0 else 0.0
        return {
            "total_slots": total,
            "active_slots": active,
            "padding_slots": padding,
            "choked_slots": choked,
            "active_ratio": round(active_ratio, 6),
        }
