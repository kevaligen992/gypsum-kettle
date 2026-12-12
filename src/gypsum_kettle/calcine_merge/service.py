"""Public service facade for deterministic multi-shard hemihydrate purity reduction."""

from __future__ import annotations

from decimal import Decimal
from typing import Mapping, Optional, Sequence

from gypsum_kettle.calcine_merge.bed_reducer import (
    compute_chamber_breakdowns,
    finalize_partial_aggregate,
    merge_partial_sequence,
    reduce_aligned_batch,
)
from gypsum_kettle.calcine_merge.contracts import (
    MergeCompatibilityError,
    PartialBedAggregate,
    ReducedPurityReport,
)
from gypsum_kettle.hydrate_norm.contracts import AlignedChamberSample, AlignedShardBatch, CalibrationScale
from gypsum_kettle.hydrate_norm.service import HydrateNormService
from gypsum_kettle.stucco_feeder.contracts import ChamberShard


class CalcineMergeService:
    """Deterministic reduction service guaranteeing 5-mode numerical equivalence."""

    def __init__(self, norm_service: Optional[HydrateNormService] = None) -> None:
        self._norm = norm_service or HydrateNormService()

    def reduce_batch(
        self,
        batch: AlignedShardBatch,
        chamber_weights: Optional[Mapping[str, Decimal]] = None,
    ) -> PartialBedAggregate:
        """Reduce a single aligned shard batch into an associative partial aggregate."""
        return reduce_aligned_batch(batch, chamber_weights=chamber_weights)

    def merge_partials(self, partials: Sequence[PartialBedAggregate]) -> PartialBedAggregate:
        """Merge a non-empty sequence of partial aggregates deterministically in O(N)."""
        if not partials:
            raise MergeCompatibilityError("Cannot merge an empty sequence of partial aggregates")
        ordered = sorted(partials, key=lambda p: (p.canonical_keys[0] if p.canonical_keys else "", p.digest))
        return merge_partial_sequence(ordered)

    def reduce_aligned_batches(
        self,
        batches: Sequence[AlignedShardBatch],
        chamber_weights: Optional[Mapping[str, Decimal]] = None,
    ) -> ReducedPurityReport:
        """Reduce multiple aligned shards and return finalized lot purity + chamber breakdowns."""
        if not batches:
            raise MergeCompatibilityError("No aligned shard batches supplied for reduction")
        partials = [self.reduce_batch(batch, chamber_weights=chamber_weights) for batch in batches]
        merged = self.merge_partials(partials)
        all_samples: list[AlignedChamberSample] = []
        for batch in batches:
            all_samples.extend(batch.samples)
        breakdowns = compute_chamber_breakdowns(all_samples)
        return finalize_partial_aggregate(merged, breakdowns=breakdowns)

    def align_and_reduce_shards(
        self,
        shards: Sequence[ChamberShard],
        scale: CalibrationScale,
        chamber_weights: Optional[Mapping[str, Decimal]] = None,
    ) -> ReducedPurityReport:
        """Align raw chamber shards with HydrateNormService and run deterministic reduction."""
        aligned_batches = self._norm.align_shards(shards, scale)
        return self.reduce_aligned_batches(aligned_batches, chamber_weights=chamber_weights)
