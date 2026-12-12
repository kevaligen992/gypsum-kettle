"""Public service facade for thermal microbatch accumulation and steam pressure steps."""

from __future__ import annotations

from decimal import Decimal
import hashlib
from typing import Optional

from gypsum_kettle.calcine_merge.contracts import ReducedPurityReport
from gypsum_kettle.kiln_registry.contracts import SteamStepRecord, ThermalAccumSnapshot
from gypsum_kettle.kiln_registry.service import KilnRegistryService
from gypsum_kettle.steam_scheduler.contracts import (
    EarlyAdjustPolicy,
    EarlyAdjustVerdict,
    ScheduleConfig,
    StaleVersionAccumError,
    EarlyAdjustBlockedError,
    SteamScheduleError,
    SteamStepDecision,
    ThermalAccumState,
)
from gypsum_kettle.steam_scheduler.early_arbiter import adjudicate_early_adjust
from gypsum_kettle.steam_scheduler.heat_accum import (
    accumulate_report,
    compute_accum_snapshot_digest,
    compute_steam_adjustment,
    init_empty_accum,
    mark_gap_cycle,
)


class SteamSchedulerService:
    """Coordinates microbatch thermal load accumulation and CAS-guarded steam updates.

    In-flight accumulator state is mirrored to the SQLite WAL ledger on every cycle, so after
    a process restart the half-furnace thermal load resumes exactly where it stopped, and every
    committed steam adjustment is appended to an immutable per-kettle ledger.
    """

    def __init__(
        self,
        registry: KilnRegistryService,
        config: Optional[ScheduleConfig] = None,
    ) -> None:
        self._registry = registry
        self._config = config or ScheduleConfig()
        self._accumulators: dict[str, ThermalAccumState] = {}

    @property
    def config(self) -> ScheduleConfig:
        return self._config

    def get_accumulator(self, kettle_id: str) -> Optional[ThermalAccumState]:
        return self._accumulators.get(kettle_id)

    def list_steam_steps(self, kettle_id: str) -> list[SteamStepRecord]:
        """Return the durable steam adjustment ledger for one kettle in step order."""
        return self._registry.list_steam_steps(kettle_id)

    def flush_accumulator(self, kettle_id: str) -> None:
        """Discard in-flight microbatch thermal load state (used on version rollback)."""
        self._accumulators.pop(kettle_id, None)
        self._registry.clear_thermal_accum_snapshot(kettle_id)

    def recover_accumulator(self, kettle_id: str) -> Optional[ThermalAccumState]:
        """Restore an in-flight accumulator from the WAL snapshot after an interruption.

        Snapshots bound to a rule version that is no longer active are treated as dirty and
        discarded, preserving version isolation across restarts.
        """
        snapshot = self._registry.get_thermal_accum_snapshot(kettle_id)
        if snapshot is None:
            return None
        active_rule = self._registry.get_active_rule(kettle_id)
        if snapshot.version_id != active_rule.version_id:
            self._registry.clear_thermal_accum_snapshot(kettle_id)
            return None
        state = ThermalAccumState(
            kettle_id=snapshot.kettle_id,
            rule_version=snapshot.version_id,
            microbatch_steps=snapshot.microbatch_steps,
            target_accum_steps=snapshot.target_accum_steps,
            accum_thermal_err=snapshot.accum_thermal_err,
            accum_purity_weighted=snapshot.accum_purity_weighted,
            accum_feed_weight=snapshot.accum_feed_weight,
            pending_lots=snapshot.pending_lots,
            gap_cycles=snapshot.gap_cycles,
            last_valid_feed_tph=snapshot.last_valid_feed_tph,
            current_feed_tph=snapshot.current_feed_tph,
        )
        if compute_accum_snapshot_digest(state) != snapshot.digest:
            raise SteamScheduleError(f"Thermal accumulator snapshot digest mismatch for {kettle_id}")
        self._accumulators[kettle_id] = state
        return state

    def _persist_snapshot(self, state: ThermalAccumState) -> None:
        snapshot = ThermalAccumSnapshot(
            kettle_id=state.kettle_id,
            version_id=state.rule_version,
            microbatch_steps=state.microbatch_steps,
            target_accum_steps=state.target_accum_steps,
            accum_thermal_err=state.accum_thermal_err,
            accum_purity_weighted=state.accum_purity_weighted,
            accum_feed_weight=state.accum_feed_weight,
            pending_lots=state.pending_lots,
            gap_cycles=state.gap_cycles,
            last_valid_feed_tph=state.last_valid_feed_tph,
            current_feed_tph=state.current_feed_tph,
            digest=compute_accum_snapshot_digest(state),
        )
        self._registry.save_thermal_accum_snapshot(snapshot)

    def _load_or_init(self, kettle_id: str, active_version: str) -> ThermalAccumState:
        current = self._accumulators.get(kettle_id)
        if current is None:
            current = self.recover_accumulator(kettle_id)
        if current is None:
            current = init_empty_accum(kettle_id, active_version, self._config.target_accum_steps)
        elif current.rule_version != active_version:
            raise StaleVersionAccumError(
                f"Dirty accumulator bound to '{current.rule_version}' cannot mix with active '{active_version}'"
            )
        return current

    def accumulate_microbatch(self, report: ReducedPurityReport) -> ThermalAccumState:
        """Accumulate a reduced purity report after enforcing active rule version isolation."""
        active_rule = self._registry.get_active_rule(report.kettle_id)
        if report.rule_version != active_rule.version_id:
            raise StaleVersionAccumError(
                f"Rejected stale microbatch version '{report.rule_version}'; active is '{active_rule.version_id}'"
            )
        current = self._load_or_init(report.kettle_id, active_rule.version_id)
        updated = accumulate_report(current, report, self._config)
        self._accumulators[report.kettle_id] = updated
        self._persist_snapshot(updated)
        return updated

    def record_missing_cycle(self, kettle_id: str) -> ThermalAccumState:
        """Mark a report gap (missing/blocked/empty cycle) without moving the feed baseline."""
        active_rule = self._registry.get_active_rule(kettle_id)
        current = self._load_or_init(kettle_id, active_rule.version_id)
        updated = mark_gap_cycle(current)
        self._accumulators[kettle_id] = updated
        self._persist_snapshot(updated)
        return updated

    def evaluate_early_adjust(
        self,
        kettle_id: str,
        current_feed_tph: Decimal,
        policy: Optional[EarlyAdjustPolicy] = None,
    ) -> EarlyAdjustVerdict:
        """Let the system arbitrate whether an early steam step is currently permitted."""
        active_rule = self._registry.get_active_rule(kettle_id)
        state = self._load_or_init(kettle_id, active_rule.version_id)
        effective_policy = policy or self._config.early_adjust_policy
        return adjudicate_early_adjust(state, Decimal(current_feed_tph), effective_policy)

    def apply_steam_step(
        self,
        kettle_id: str,
        force: bool = False,
        expected_revision: Optional[int] = None,
        early_feed_tph: Optional[Decimal] = None,
    ) -> Optional[SteamStepDecision]:
        """Apply clipped, decay-scheduled steam update and commit checkpoint via CAS.

        Trigger precedence:
        * ``force=True`` -> unconditional operator/system forced step (``FORCED``).
        * an early wet-feed shock that passes system arbitration -> ``EARLY_WET_FEED_SHOCK``.
        * a full microbatch quota -> ``FULL_ACCUM``.
        A pending report gap or a sub-threshold feed change suppresses the step entirely so the
        valve never oscillates on incomplete telemetry.
        """
        state = self._accumulators.get(kettle_id)
        if state is None or state.accum_feed_weight <= Decimal("0"):
            return None

        active_rule = self._registry.get_active_rule(kettle_id)
        if state.rule_version != active_rule.version_id:
            raise StaleVersionAccumError(
                f"Cannot apply steam step from stale accumulator version '{state.rule_version}'"
            )
        checkpoint = self._registry.get_checkpoint(kettle_id)
        if checkpoint.version_id != active_rule.version_id:
            raise SteamScheduleError(
                f"Checkpoint version '{checkpoint.version_id}' out of sync with active '{active_rule.version_id}'"
            )

        trigger: str
        if force:
            trigger = "FORCED"
        elif state.is_ready:
            trigger = "FULL_ACCUM"
        else:
            verdict = adjudicate_early_adjust(
                state,
                Decimal(early_feed_tph) if early_feed_tph is not None else state.current_feed_tph,
                self._config.early_adjust_policy,
            )
            if not verdict.allowed:
                if early_feed_tph is not None:
                    raise EarlyAdjustBlockedError(verdict.reason)
                return None
            trigger = verdict.trigger

        rev = checkpoint.revision if expected_revision is None else expected_revision
        mean_err, raw_delta, clipped_delta, was_clipped, decay, next_steam, updated_ema = compute_steam_adjustment(
            state=state,
            current_steam_bar=checkpoint.steam_target_bar,
            current_purity_ema=checkpoint.purity_ema,
            step_index=checkpoint.step_count,
            config=self._config,
        )
        next_step_count = checkpoint.step_count + 1
        fresh_state = init_empty_accum(kettle_id, active_rule.version_id, self._config.target_accum_steps)
        step_digest = hashlib.sha256(
            "|".join(
                (
                    kettle_id,
                    active_rule.version_id,
                    str(next_step_count),
                    str(mean_err),
                    str(clipped_delta),
                    str(decay),
                    str(next_steam),
                    str(updated_ema),
                    ",".join(state.pending_lots),
                    trigger,
                )
            ).encode("utf-8")
        ).hexdigest()[:16]
        step_record = SteamStepRecord(
            kettle_id=kettle_id,
            step_index=next_step_count,
            version_id=active_rule.version_id,
            revision=rev + 1,
            mean_thermal_err_pct=mean_err,
            clipped_delta_bar=clipped_delta,
            decay_factor=decay,
            previous_steam_bar=checkpoint.steam_target_bar,
            next_steam_bar=next_steam,
            updated_purity_ema=updated_ema,
            pending_lots=state.pending_lots,
            trigger=trigger,
            digest=step_digest,
        )
        updated_cp = self._registry.commit_checkpoint_with_step(
            kettle_id=kettle_id,
            version_id=active_rule.version_id,
            expected_revision=rev,
            step_count=next_step_count,
            steam_target_bar=next_steam,
            purity_ema=updated_ema,
            step_record=step_record,
            snapshot=None,
        )
        self._accumulators[kettle_id] = fresh_state
        return SteamStepDecision(
            kettle_id=kettle_id,
            rule_version=active_rule.version_id,
            revision=updated_cp.revision,
            step_index=updated_cp.step_count,
            mean_thermal_err_pct=mean_err,
            raw_delta_bar=raw_delta,
            clipped_delta_bar=clipped_delta,
            was_clipped=was_clipped,
            decay_factor=decay,
            previous_steam_bar=checkpoint.steam_target_bar,
            next_steam_bar=updated_cp.steam_target_bar,
            updated_purity_ema=updated_cp.purity_ema,
            checkpoint_digest=updated_cp.digest,
            trigger=trigger,
            pending_lots=state.pending_lots,
        )
