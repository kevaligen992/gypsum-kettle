"""Public service facade for thermal microbatch accumulation and steam pressure steps."""

from __future__ import annotations

from decimal import Decimal
from typing import Optional

from gypsum_kettle.calcine_merge.contracts import ReducedPurityReport
from gypsum_kettle.kiln_registry.service import KilnRegistryService
from gypsum_kettle.steam_scheduler.contracts import (
    ScheduleConfig,
    StaleVersionAccumError,
    SteamScheduleError,
    SteamStepDecision,
    ThermalAccumState,
)
from gypsum_kettle.steam_scheduler.heat_accum import (
    accumulate_report,
    compute_steam_adjustment,
    init_empty_accum,
)


class SteamSchedulerService:
    """Coordinates microbatch thermal load accumulation and CAS-guarded steam updates."""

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

    def flush_accumulator(self, kettle_id: str) -> None:
        """Discard in-flight microbatch thermal load state (used on version rollback)."""
        self._accumulators.pop(kettle_id, None)

    def accumulate_microbatch(self, report: ReducedPurityReport) -> ThermalAccumState:
        """Accumulate a reduced purity report after enforcing active rule version isolation."""
        active_rule = self._registry.get_active_rule(report.kettle_id)
        if report.rule_version != active_rule.version_id:
            raise StaleVersionAccumError(
                f"Rejected stale microbatch version '{report.rule_version}'; active is '{active_rule.version_id}'"
            )
        current = self._accumulators.get(report.kettle_id)
        if current is None:
            current = init_empty_accum(report.kettle_id, active_rule.version_id, self._config.target_accum_steps)
        elif current.rule_version != active_rule.version_id:
            raise StaleVersionAccumError(
                f"Dirty accumulator bound to '{current.rule_version}' cannot mix with active '{active_rule.version_id}'"
            )
        updated = accumulate_report(current, report, self._config)
        self._accumulators[report.kettle_id] = updated
        return updated

    def apply_steam_step(
        self,
        kettle_id: str,
        force: bool = False,
        expected_revision: Optional[int] = None,
    ) -> Optional[SteamStepDecision]:
        """Apply clipped, decay-scheduled steam update and commit checkpoint via CAS."""
        state = self._accumulators.get(kettle_id)
        if state is None or state.accum_feed_weight <= Decimal("0"):
            return None
        if not force and not state.is_ready:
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

        rev = checkpoint.revision if expected_revision is None else expected_revision
        mean_err, raw_delta, clipped_delta, was_clipped, decay, next_steam, updated_ema = compute_steam_adjustment(
            state=state,
            current_steam_bar=checkpoint.steam_target_bar,
            current_purity_ema=checkpoint.purity_ema,
            step_index=checkpoint.step_count,
            config=self._config,
        )
        updated_cp = self._registry.update_checkpoint_cas(
            kettle_id=kettle_id,
            version_id=active_rule.version_id,
            expected_revision=rev,
            step_count=checkpoint.step_count + 1,
            thermal_load_acc=Decimal("0"),
            steam_target_bar=next_steam,
            purity_ema=updated_ema,
        )
        self._accumulators[kettle_id] = init_empty_accum(
            kettle_id, active_rule.version_id, self._config.target_accum_steps
        )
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
        )
