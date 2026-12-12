"""Internal overburn quarantine weighting and exact drift-gate evaluation kernel."""

from __future__ import annotations

from decimal import Decimal, ROUND_HALF_EVEN, localcontext
from typing import Sequence

from gypsum_kettle.calcine_merge.contracts import ChamberPurityBreakdown, ReducedPurityReport
from gypsum_kettle.kiln_registry.contracts import KilnRuleVersion, QuarantineShardRecord

PCT_QUANT = Decimal("0.0000000001")
SEVERE_OVERBURN_MULT = Decimal("1.5")
MODERATE_DOWNWEIGHT = Decimal("0.25")
SEVERE_DOWNWEIGHT = Decimal("0")


def classify_overburned_chambers(
    report: ReducedPurityReport,
    rule: KilnRuleVersion,
) -> tuple[dict[str, Decimal], list[QuarantineShardRecord]]:
    """Assign weight factors to chambers and build quarantine records for overburned shards."""
    cap = Decimal(str(rule.anhydrite_cap_pct))
    severe_cap = cap * SEVERE_OVERBURN_MULT
    weights: dict[str, Decimal] = {}
    quarantines: list[QuarantineShardRecord] = []

    for brk in report.chamber_breakdowns:
        if brk.anhydrite_pct > severe_cap:
            weights[brk.chamber_id] = SEVERE_DOWNWEIGHT
            quarantines.append(
                QuarantineShardRecord(
                    quarantine_id=f"{report.kettle_id}:{report.calcine_lot}:{brk.chamber_id}",
                    calcine_lot=report.calcine_lot,
                    kettle_id=report.kettle_id,
                    chamber_id=brk.chamber_id,
                    version_id=report.rule_version,
                    reason="SEVERE_ANHYDRITE_OVERBURN",
                    anhydrite_pct=brk.anhydrite_pct,
                    weight_factor=SEVERE_DOWNWEIGHT,
                )
            )
        elif brk.anhydrite_pct > cap:
            weights[brk.chamber_id] = MODERATE_DOWNWEIGHT
            quarantines.append(
                QuarantineShardRecord(
                    quarantine_id=f"{report.kettle_id}:{report.calcine_lot}:{brk.chamber_id}",
                    calcine_lot=report.calcine_lot,
                    kettle_id=report.kettle_id,
                    chamber_id=brk.chamber_id,
                    version_id=report.rule_version,
                    reason="BORDERLINE_ANHYDRITE_OVERBURN",
                    anhydrite_pct=brk.anhydrite_pct,
                    weight_factor=MODERATE_DOWNWEIGHT,
                )
            )
        else:
            weights[brk.chamber_id] = Decimal("1")

    return weights, quarantines


def recompute_downweighted_purity(
    report: ReducedPurityReport,
    chamber_weights: dict[str, Decimal],
) -> tuple[Decimal, Decimal]:
    """Deterministically recompute effective purity and anhydrite after chamber downweighting."""
    breakdowns: Sequence[ChamberPurityBreakdown] = report.chamber_breakdowns
    if not breakdowns:
        return report.hemihydrate_pct, report.anhydrite_pct

    with localcontext() as ctx:
        ctx.prec = 28
        w_total = Decimal("0")
        p_num = Decimal("0")
        a_num = Decimal("0")
        for brk in sorted(breakdowns, key=lambda item: item.chamber_id):
            factor = chamber_weights.get(brk.chamber_id, Decimal("1"))
            if factor <= Decimal("0") or brk.total_feed_tph <= Decimal("0"):
                continue
            eff_w = brk.total_feed_tph * factor
            w_total += eff_w
            p_num += eff_w * brk.hemihydrate_pct
            a_num += eff_w * brk.anhydrite_pct
        if w_total <= Decimal("0"):
            return Decimal("0").quantize(PCT_QUANT), report.anhydrite_pct
        eff_purity = (p_num / w_total).quantize(PCT_QUANT, rounding=ROUND_HALF_EVEN)
        eff_anhydrite = (a_num / w_total).quantize(PCT_QUANT, rounding=ROUND_HALF_EVEN)
    return eff_purity, eff_anhydrite


def compute_restored_purity_ema(commit_purities: Sequence[Decimal], default_purity: Decimal = Decimal("94.000000")) -> Decimal:
    """Recompute exact mean purity over remaining non-retracted commits."""
    if not commit_purities:
        return default_purity.quantize(Decimal("0.000001"))
    with localcontext() as ctx:
        ctx.prec = 28
        total = sum(commit_purities, Decimal("0"))
        mean = total / Decimal(len(commit_purities))
        return mean.quantize(Decimal("0.000001"), rounding=ROUND_HALF_EVEN)
