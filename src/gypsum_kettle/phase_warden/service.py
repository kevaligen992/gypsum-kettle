"""Public service facade for phase drift gating, quarantine, retraction, and rollback guard."""

from __future__ import annotations

from decimal import Decimal
from typing import Optional

from gypsum_kettle.calcine_merge.contracts import ReducedPurityReport
from gypsum_kettle.kiln_registry.contracts import BatchCommitRecord
from gypsum_kettle.kiln_registry.service import KilnRegistryService
from gypsum_kettle.phase_warden.contracts import (
    DriftEvaluation,
    PhaseWardenError,
    RetractionOutcome,
    RollbackGuardResult,
    StaleVersionRejectedError,
)
from gypsum_kettle.phase_warden.overburn_gate import (
    classify_overburned_chambers,
    compute_restored_purity_ema,
    recompute_downweighted_purity,
)
from gypsum_kettle.steam_scheduler.service import SteamSchedulerService


class PhaseWardenService:
    """Enforces overburn quarantine, purity drift gates, late retractions, and safe rollbacks."""

    def __init__(
        self,
        registry: KilnRegistryService,
        scheduler: Optional[SteamSchedulerService] = None,
    ) -> None:
        self._registry = registry
        self._scheduler = scheduler

    def evaluate_and_commit_lot(
        self,
        report: ReducedPurityReport,
        commit_key: Optional[str] = None,
    ) -> DriftEvaluation:
        """Inspect overburned chambers, check purity drift against active rule, and persist commit."""
        active_rule = self._registry.get_active_rule(report.kettle_id)
        if report.rule_version != active_rule.version_id:
            raise StaleVersionRejectedError(
                f"Lot {report.calcine_lot} version '{report.rule_version}' != active '{active_rule.version_id}'"
            )

        checkpoint = self._registry.get_checkpoint(report.kettle_id)
        weights, quarantines = classify_overburned_chambers(report, active_rule)
        for q_record in quarantines:
            self._registry.record_quarantine_shard(q_record)

        eff_purity, eff_anhydrite = recompute_downweighted_purity(report, weights)
        baseline = checkpoint.purity_ema
        drift_pct = abs(eff_purity - baseline)
        drift_limit = Decimal(str(active_rule.drift_limit_pct))

        passed = eff_purity > Decimal("0") and drift_pct <= drift_limit
        if not passed:
            action = "REJECT_DRIFT"
        elif quarantines:
            action = "DOWNWEIGHT_QUARANTINE"
        else:
            action = "ACCEPT"

        created_new = False
        if passed:
            key = commit_key or f"{report.kettle_id}:{report.calcine_lot}:{report.rule_version}"
            commit = BatchCommitRecord(
                commit_key=key,
                calcine_lot=report.calcine_lot,
                kettle_id=report.kettle_id,
                version_id=report.rule_version,
                payload_digest=report.canonical_digest,
                hemihydrate_pct=eff_purity,
                anhydrite_pct=eff_anhydrite,
                active_slots=report.active_count,
                state="COMMITTED",
            )
            _, created_new = self._registry.record_batch_commit(commit)

        return DriftEvaluation(
            calcine_lot=report.calcine_lot,
            kettle_id=report.kettle_id,
            rule_version=report.rule_version,
            baseline_purity_pct=baseline,
            pre_quarantine_purity_pct=report.hemihydrate_pct,
            effective_purity_pct=eff_purity,
            effective_anhydrite_pct=eff_anhydrite,
            drift_pct=drift_pct,
            drift_limit_pct=drift_limit,
            passed=passed,
            action=action,
            quarantined_chambers=tuple(q.chamber_id for q in quarantines),
            chamber_weights=weights,
            commit_created=created_new,
        )

    def retract_late_lot(self, kettle_id: str, calcine_lot: str) -> RetractionOutcome:
        """Retract a late-invalidated lot and recompute checkpoint purity EMA cleanly."""
        retracted = self._registry.retract_batch_commit(kettle_id, calcine_lot)
        if retracted is None:
            raise PhaseWardenError(f"No active committed lot '{calcine_lot}' found for kettle {kettle_id}")

        active_rule = self._registry.get_active_rule(kettle_id)
        remaining = self._registry.list_active_commits(kettle_id, version_id=active_rule.version_id)
        restored_ema = compute_restored_purity_ema([c.hemihydrate_pct for c in remaining])

        checkpoint = self._registry.get_checkpoint(kettle_id)
        updated_cp = self._registry.update_checkpoint_cas(
            kettle_id=kettle_id,
            version_id=active_rule.version_id,
            expected_revision=checkpoint.revision,
            step_count=checkpoint.step_count,
            thermal_load_acc=Decimal("0"),
            steam_target_bar=checkpoint.steam_target_bar,
            purity_ema=restored_ema,
        )
        if self._scheduler is not None:
            self._scheduler.flush_accumulator(kettle_id)

        return RetractionOutcome(
            calcine_lot=calcine_lot,
            kettle_id=kettle_id,
            retracted_commit_key=retracted.commit_key,
            remaining_active_lots=len(remaining),
            restored_purity_ema=updated_cp.purity_ema,
            restored_revision=updated_cp.revision,
            status="RETRACTED",
        )

    def rollback_and_isolate(self, kettle_id: str, target_version_id: str) -> RollbackGuardResult:
        """Roll back active rule version and flush any dirty pending microbatch accumulator."""
        prev_rule = self._registry.get_active_rule(kettle_id)
        flushed_steps = 0
        if self._scheduler is not None:
            accum = self._scheduler.get_accumulator(kettle_id)
            if accum is not None:
                flushed_steps = accum.microbatch_steps
            self._scheduler.flush_accumulator(kettle_id)

        new_active = self._registry.rollback_rule_version(kettle_id, target_version_id)
        checkpoint = self._registry.get_checkpoint(kettle_id)
        return RollbackGuardResult(
            kettle_id=kettle_id,
            previous_version_id=prev_rule.version_id,
            active_version_id=new_active.version_id,
            flushed_dirty_steps=flushed_steps,
            checkpoint_revision=checkpoint.revision,
            checkpoint_digest=checkpoint.digest,
        )
