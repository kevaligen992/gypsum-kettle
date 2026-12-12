"""Public contracts for reconciliation auditing, 5-mode replay, and O(N) benchmarks."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True)
class FiveModeEquivalenceReport:
    """Comparison across single, microbatch, full-batch, shuffled, and padded multi-shard paths."""

    calcine_lot: str
    kettle_id: str
    rule_version: str
    modes: dict[str, dict[str, Any]]
    max_purity_drift: float
    max_anhydrite_drift: float
    max_std_drift: float
    digests_identical: bool
    version_swap_isolated: bool
    passed: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ReconcileAuditReport:
    """End-to-end pre/post batch reconciliation diagnostics for a calcination lot."""

    calcine_lot: str
    kettle_id: str
    active_version: str
    raw_records: int
    active_records: int
    padding_ignored: int
    choked_ignored: int
    quarantined_chambers: tuple[str, ...]
    quarantine_count: int
    pre_quarantine_purity_pct: float
    post_quarantine_purity_pct: float
    batch_drift_pct: float
    warden_action: str
    steam_target_bar: float
    checkpoint_revision: int
    reconcile_digest: str
    aligned: bool

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["quarantined_chambers"] = list(self.quarantined_chambers)
        return data


@dataclass(frozen=True)
class LinearBenchReport:
    """Throughput, P95 microbatch latency, memory peak, and O(N) scaling verification."""

    items: int
    batch_size: int
    batches: int
    elapsed_ms: float
    throughput_items_per_sec: float
    p95_batch_latency_ms: float
    peak_memory_kb: float
    small_n_items: int
    small_n_ms: float
    scaling_ratio: float
    linear_ok: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
