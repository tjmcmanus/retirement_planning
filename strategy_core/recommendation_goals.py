"""
Recommendation Goals — Tax Strategy Recommendation Engine

Defines the goal enum, stage relevance filters, scoring functions, and
healthcare constraint logic used by the recommendation engine.

Each Goal has:
  - A human-readable label and description
  - A list of life-stage names where it is relevant (shown in UI)
  - A ``score()`` callable: list[YearlyStrategy] → float (higher = better)
  - An ``irmaa_weight`` and ``aca_weight`` to control healthcare constraint strictness

Healthcare modes (derived from config):
  - "employer"  : employer-sponsored coverage, no MAGI guards needed
  - "aca"       : ACA marketplace, MAGI must stay below 400% FPL cliff
  - "retiree"   : employer retiree coverage, no ACA cliff, no IRMAA yet
  - "medicare"  : Medicare Parts B/D + IRMAA surcharges apply
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, List, Optional

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# ROTH CONVERSION TARGET → max_conversion_rate mapping
# ---------------------------------------------------------------------------
# These rates feed directly into the stage.calculate_strategy() kwargs as
# max_conversion_rate (a fraction, e.g. 0.22 for 22%).
CONVERSION_TARGET_RATES: dict[str, float] = {
    "none":     0.00,
    "fill_0":   0.00,
    "fill_10":  0.10,
    "fill_12":  0.12,
    "irmaa_1":  0.12,
    "fill_22":  0.22,
    "irmaa_2":  0.22,
    "irmaa_3":  0.22,
    "irmaa_4":  0.24,
    "fill_24":  0.24,
    "fill_32":  0.32,
    "irmaa_5":  0.32,
    "fill_35":  0.35,
    "max":      0.37,
}

# IRMAA-tier conversions are identical to tax-bracket fill in terms of
# the max rate but add a MAGI ceiling check.  We flag them separately so the
# engine knows to guard MAGI against the IRMAA threshold.
IRMAA_GUARDED_TARGETS: set[str] = {"irmaa_1", "irmaa_2", "irmaa_3", "irmaa_4", "irmaa_5"}

# IRMAA tier MAGI thresholds (MFJ, 2026 approximations, indexed annually)
# tier_number → lower MAGI bound for that surcharge tier
IRMAA_MFJ_THRESHOLDS_2026: dict[int, float] = {
    0: 0.0,          # Base: no surcharge
    1: 212_000.0,
    2: 266_000.0,
    3: 334_000.0,
    4: 400_000.0,
    5: 750_000.0,
}


# ---------------------------------------------------------------------------
# Healthcare mode derivation
# ---------------------------------------------------------------------------

def get_healthcare_mode_for_year(year: int, age_primary: int, age_spouse: int) -> str:
    """
    Return the healthcare coverage mode for a given year / age pair.

    Returns one of: "employer" | "aca" | "retiree" | "medicare"

    Logic:
    - If either person is 65+ → "medicare" (Medicare takes over)
    - Else look at the configured coverage type for the most relevant person
      (the younger one; they're the last to reach Medicare)
    """
    try:
        from config import get_config_manager
        cfg = get_config_manager()

        is_single = cfg.get("personal_info", "is_single_person", False)
        min_age = age_primary if is_single else min(age_primary, age_spouse)

        # Medicare kicks in once EITHER person crosses 65 (they can be on Medicare
        # before the household is fully there).  Use max age for the trigger.
        max_age = age_primary if is_single else max(age_primary, age_spouse)
        if max_age >= 65:
            return "medicare"

        # Pre-Medicare: check configured coverage type.
        # We read person1's coverage as the representative household setting.
        p1_birth_date = cfg.get("personal_info", "person1_birth_date", "1965-01-01")
        p1_retirement_year = None
        try:
            p1_ret_date = cfg.get("personal_info", "person1_retirement_date", None)
            if p1_ret_date:
                p1_retirement_year = int(str(p1_ret_date).split("-")[0])
        except Exception:
            pass

        is_retired = (p1_retirement_year is not None and year >= p1_retirement_year)
        coverage_key = "retirement_coverage_type" if is_retired else "preretirement_coverage_type"
        coverage = cfg.get("healthcare", f"person1_{coverage_key}", "Employer") or "Employer"

        if "ACA" in str(coverage) or "Marketplace" in str(coverage):
            return "aca"
        if "Retiree" in str(coverage):
            return "retiree"
        return "employer"

    except Exception as exc:
        logger.warning("Could not determine healthcare mode for year %d: %s", year, exc)
        return "employer"


def get_household_size() -> int:
    """
    Derive household size from config: 1 (single) or 2 (couple) + children.

    Children who are under 18 and listed in personal_info.children count as
    dependents for ACA Federal Poverty Level calculations.
    """
    try:
        from config import get_config_manager
        import datetime as _dt
        cfg = get_config_manager()

        is_single = cfg.get("personal_info", "is_single_person", False)
        base = 1 if is_single else 2

        children = cfg.get("personal_info", "children", []) or []
        current_year = _dt.date.today().year
        minor_count = 0
        for child in children:
            try:
                birth_year = int(str(child.get("birth_date", "2000-01-01")).split("-")[0])
                if (current_year - birth_year) < 18:
                    minor_count += 1
            except Exception:
                pass

        return base + minor_count
    except Exception:
        return 2  # safe default: couple without dependents


def get_aca_magi_cliff(year: int, household_size: int) -> float:
    """
    Return the ACA 400% FPL MAGI cliff for the given year and household size.

    Above this income, all APTC (advance premium tax credits) are lost.
    """
    try:
        # Read from medicare_premiums.csv (which carries FPL values)
        from load_data import get_medicare_premiums
        row_df = get_medicare_premiums(year)
        if not row_df.empty:
            row = row_df.iloc[0]
            fpl_base = float(row.get("fpl_base", 15_060))
            fpl_per_person = float(row.get("fpl_per_person", 5_380))
        else:
            fpl_base = 15_060.0
            fpl_per_person = 5_380.0
    except Exception:
        fpl_base = 15_060.0
        fpl_per_person = 5_380.0

    fpl = fpl_base + fpl_per_person * max(0, household_size - 1)
    return fpl * 4.0  # 400% FPL cliff


# ---------------------------------------------------------------------------
# Goal definitions
# ---------------------------------------------------------------------------

STAGE_1 = "Stage 1: Accumulation"
STAGE_2 = "Stage 2: Prep for Retirement"
STAGE_3 = "Stage 3: Early Retirement"
STAGE_4 = "Stage 4: Medicare"
STAGE_5 = "Stage 5: Social Security"
STAGE_6 = "Stage 6: RMD"
STAGE_7 = "Stage 7: Surviving Spouse"


@dataclass
class GoalDefinition:
    """Definition of a recommendation goal."""
    id: str
    label: str
    description: str
    # Life stages where this goal is relevant (shown in the UI goal selector)
    relevant_stages: List[str]
    # Scoring function: takes list of YearlyStrategy objects, returns float (higher = better)
    score_fn: Callable[[list], float]
    # Whether this goal enforces the IRMAA MAGI guard per year
    enforce_irmaa_guard: bool = False
    # Whether this goal enforces the ACA MAGI cliff guard
    enforce_aca_guard: bool = False
    # Candidate conversion targets to try (IDs from CONVERSION_TARGET_RATES)
    candidate_targets: List[str] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.candidate_targets is None:
            self.candidate_targets = ["none", "fill_12", "fill_22", "fill_24", "max"]


# ---------------------------------------------------------------------------
# Scoring helpers
# ---------------------------------------------------------------------------

def _total_taxes(results: list) -> float:
    """Sum all federal + state + IRMAA taxes across the horizon."""
    return sum(
        getattr(r, 'federal_tax', 0) + getattr(r, 'state_tax', 0) + getattr(r, 'irmaa_penalty', 0)
        for r in results
    )


def _total_portfolio_at_end(results: list) -> float:
    """Final year total portfolio value."""
    if not results:
        return 0.0
    last = results[-1]
    return (
        getattr(last, 'cash_balance', 0) +
        getattr(last, 'taxable_balance', 0) +
        getattr(last, 'traditional_balance', 0) +
        getattr(last, 'roth_balance', 0)
    )


def _after_tax_estate(results: list) -> float:
    """
    Weighted after-tax estate value: Roth × 1.5 + Taxable × 0.85 + Traditional × 0.65.

    Weights reflect: inherited Roth (10-year tax-free growth), taxable with step-up
    basis, and inherited Traditional at estimated ~35% future income tax.
    """
    if not results:
        return 0.0
    last = results[-1]
    return (
        getattr(last, 'roth_balance', 0) * 1.5 +
        getattr(last, 'taxable_balance', 0) * 0.85 +
        getattr(last, 'traditional_balance', 0) * 0.65 +
        getattr(last, 'cash_balance', 0) * 1.0
    )


def _roth_at_end(results: list) -> float:
    if not results:
        return 0.0
    return getattr(results[-1], 'roth_balance', 0)


def _traditional_at_rmd_start(results: list) -> float:
    """Traditional balance at the first year RMDs appear (smallest = better for RMD goal)."""
    for r in results:
        if getattr(r, 'rmd_amount', 0) > 0:
            return getattr(r, 'traditional_balance', 0)
    # No RMDs in horizon — use final Traditional balance
    return getattr(results[-1], 'traditional_balance', 0) if results else 0.0


def _total_irmaa(results: list) -> float:
    return sum(getattr(r, 'irmaa_penalty', 0) for r in results)


def _tax_efficient_alignment_score(results: list) -> float:
    """
    Score for the Tax-Efficient Account Alignment goal.

    Target allocations (as % of total portfolio):
      - Traditional (tax-deferred):  40–60%
      - Roth (tax-free):             20–30%
      - Cash + Brokerage (liquid):   20–30%

    Scoring:
      - For each year in the last half of the horizon (where alignment
        matters most), compute how far each bucket is outside its band.
      - Penalty = sum of squared exceedances outside the band.
        Inside the band → zero penalty for that bucket.
      - Also subtract a small fraction of total taxes paid (we still want
        to avoid paying more in taxes than necessary to reach alignment).
      - Score = -(total_penalty + taxes * 0.0001)
        Higher (less negative) = closer to target bands = better.
    """
    if not results:
        return 0.0

    # Evaluate only the second half of the horizon; early years are still
    # building toward the target so penalising them too harshly distorts selection.
    half = max(1, len(results) // 2)
    scored_results = results[half:]

    total_penalty = 0.0
    for r in scored_results:
        total = (
            getattr(r, 'cash_balance', 0) +
            getattr(r, 'taxable_balance', 0) +
            getattr(r, 'traditional_balance', 0) +
            getattr(r, 'roth_balance', 0)
        )
        if total <= 0:
            continue

        trad_pct   = getattr(r, 'traditional_balance', 0) / total
        roth_pct   = getattr(r, 'roth_balance', 0) / total
        liquid_pct = (getattr(r, 'cash_balance', 0) + getattr(r, 'taxable_balance', 0)) / total

        # Deviation outside the band (0 if inside, positive if outside)
        trad_dev   = max(0.0, trad_pct   - 0.60) + max(0.0, 0.40 - trad_pct)
        roth_dev   = max(0.0, roth_pct   - 0.30) + max(0.0, 0.20 - roth_pct)
        liquid_dev = max(0.0, liquid_pct  - 0.30) + max(0.0, 0.20 - liquid_pct)

        # Squared penalty: heavily punish large exceedances
        total_penalty += (trad_dev ** 2 + roth_dev ** 2 + liquid_dev ** 2)

    taxes = _total_taxes(results)
    # Scale penalty to same magnitude as the tax term so both matter
    return -(total_penalty * 10_000 + taxes * 0.0001)


def _rmd_net_need_deviation(results: list) -> float:
    """
    Score for the "RMD Covers Net Need" goal.

    Target for the first two RMD years:
        RMD ≈ Expenses + Healthcare + Taxes − Social Security

    i.e. the RMD should cover exactly what SS doesn't — no more, no
    less.  An RMD above the net need triggers unnecessary extra taxes;
    an RMD below the net need means cash shortfalls force extra draws.

    Score = −(sum of |deviation| for the first 2 RMD years)
    Higher (less negative) = closer to the target = better.
    If no RMDs appear in the horizon the score is 0 (neutral).
    """
    rmd_years_scored = 0
    total_deviation = 0.0
    for r in results:
        if getattr(r, 'rmd_amount', 0) <= 0:
            continue
        # Net need = what SS doesn't cover
        total_costs = (
            getattr(r, 'expenses', 0) +
            getattr(r, 'healthcare_costs', 0) +
            getattr(r, 'federal_tax', 0) +
            getattr(r, 'state_tax', 0) +
            getattr(r, 'irmaa_penalty', 0)
        )
        ss = getattr(r, 'ss_benefits', 0)
        net_need = max(0.0, total_costs - ss)
        deviation = abs(r.rmd_amount - net_need)
        total_deviation += deviation
        rmd_years_scored += 1
        if rmd_years_scored >= 2:
            break
    return -total_deviation  # less deviation = higher (better) score


def _total_net_spendable(results: list) -> float:
    """
    Total after-tax net spendable income across all years.

    = wages + ss_benefits + withdrawals (Roth = tax-free, Trad = already taxed in federal_tax)
    - federal_tax - state_tax - irmaa - healthcare_costs
    """
    total = 0.0
    for r in results:
        income = (
            getattr(r, 'wages', 0) +
            getattr(r, 'ss_benefits', 0) +
            getattr(r, 'roth_withdrawal', 0) +
            getattr(r, 'traditional_withdrawal', 0) +
            getattr(r, 'cash_withdrawal', 0) +
            getattr(r, 'taxable_withdrawal', 0) +
            getattr(r, 'rmd_amount', 0)
        )
        outflow = (
            getattr(r, 'federal_tax', 0) +
            getattr(r, 'state_tax', 0) +
            getattr(r, 'irmaa_penalty', 0) +
            getattr(r, 'healthcare_costs', 0)
        )
        total += income - outflow
    return total


# ---------------------------------------------------------------------------
# Goal registry
# ---------------------------------------------------------------------------

GOALS: dict[str, GoalDefinition] = {
    "maximize_accumulation": GoalDefinition(
        id="maximize_accumulation",
        label="Maximize Account Growth",
        description="Grow all accounts as fast as possible. Prioritize employer match, then optimize Roth/Traditional split by bracket.",
        relevant_stages=[STAGE_1, STAGE_2],
        score_fn=_total_portfolio_at_end,
        candidate_targets=["none", "fill_12", "fill_22"],
    ),

    "minimize_lifetime_taxes": GoalDefinition(
        id="minimize_lifetime_taxes",
        label="Minimize Lifetime Taxes",
        description="Optimize Roth conversions to pay the lowest total taxes across all years.",
        relevant_stages=[STAGE_1, STAGE_2, STAGE_3, STAGE_4, STAGE_5, STAGE_6],
        score_fn=lambda results: -_total_taxes(results),
        candidate_targets=["none", "fill_12", "irmaa_1", "fill_22", "irmaa_2", "fill_24"],
    ),

    "tax_efficient_alignment": GoalDefinition(
        id="tax_efficient_alignment",
        label="Tax-Efficient Account Alignment",
        description=(
            "Target portfolio mix: Traditional 40–60%, Roth 20–30%, "
            "Cash + Brokerage 20–30%. Uses Roth conversions to progressively "
            "rebalance toward these bands through RMD age."
        ),
        relevant_stages=[STAGE_2, STAGE_3, STAGE_4, STAGE_5, STAGE_6],
        score_fn=_tax_efficient_alignment_score,
        # Wider candidate range so the engine can find the conversion pace
        # that lands all three buckets inside their target bands.
        candidate_targets=["fill_12", "irmaa_1", "fill_22", "irmaa_2", "fill_24", "fill_32"],
    ),

    "minimize_healthcare_costs": GoalDefinition(
        id="minimize_healthcare_costs",
        label="Minimize Healthcare Costs",
        description="Keep MAGI below ACA subsidy cliff (pre-Medicare) or below IRMAA surcharge thresholds (Medicare).",
        relevant_stages=[STAGE_3, STAGE_4, STAGE_5],
        score_fn=lambda results: -(
            sum(getattr(r, 'aca_premium', 0) + getattr(r, 'irmaa_penalty', 0) for r in results)
        ),
        enforce_irmaa_guard=True,
        enforce_aca_guard=True,
        candidate_targets=["none", "fill_12", "irmaa_1", "fill_22"],
    ),

    "maximize_retirement_income": GoalDefinition(
        id="maximize_retirement_income",
        label="Maximize Retirement Income",
        description="Maximize sustainable after-tax spendable income across the planning horizon.",
        relevant_stages=[STAGE_3, STAGE_4, STAGE_5, STAGE_6],
        score_fn=_total_net_spendable,
        candidate_targets=["none", "fill_12", "fill_22", "fill_24"],
    ),

    "minimize_rmd_burden": GoalDefinition(
        id="minimize_rmd_burden",
        label="Minimize RMD Tax Burden",
        description="Use the pre-RMD Roth conversion window to shrink the Traditional balance before mandatory distributions begin.",
        relevant_stages=[STAGE_3, STAGE_4, STAGE_5, STAGE_6],
        score_fn=lambda results: -_traditional_at_rmd_start(results),
        candidate_targets=["fill_22", "fill_24", "irmaa_2", "fill_32"],
    ),

    "rmd_covers_net_need": GoalDefinition(
        id="rmd_covers_net_need",
        label="Size RMD to Cover Net Need",
        description=(
            "Shape the Traditional balance so the first two RMDs land close to "
            "Expenses + Healthcare + Taxes − Social Security — no excess that "
            "bumps you into a higher bracket, no shortfall forcing extra draws."
        ),
        relevant_stages=[STAGE_2, STAGE_3, STAGE_4, STAGE_5, STAGE_6],
        score_fn=_rmd_net_need_deviation,
        # Pre-RMD: moderate conversions shrink the Traditional balance toward the target.
        # We try several rates so the engine can find the size that lands the first
        # two RMDs closest to the net-need amount.
        candidate_targets=["none", "fill_12", "irmaa_1", "fill_22", "irmaa_2", "fill_24"],
    ),

    "legacy_wealth_transfer": GoalDefinition(
        id="legacy_wealth_transfer",
        label="Legacy & Wealth Transfer",
        description="Maximize after-tax estate value. Roth is favored (inherited Roth grows tax-free). Considers DAF for charitable legacy.",
        relevant_stages=[STAGE_5, STAGE_6, STAGE_7],
        score_fn=_after_tax_estate,
        candidate_targets=["fill_24", "fill_32", "irmaa_5", "max"],
    ),

    "balanced": GoalDefinition(
        id="balanced",
        label="Balanced (Current Plan)",
        description="Use your current configured strategy as-is. The baseline for all comparisons.",
        relevant_stages=[STAGE_1, STAGE_2, STAGE_3, STAGE_4, STAGE_5, STAGE_6, STAGE_7],
        score_fn=lambda results: _total_portfolio_at_end(results) - _total_taxes(results) * 0.3,
        candidate_targets=["fill_22"],  # the engine already uses config; single candidate
    ),
}


def goals_for_stage(stage_name: str) -> list[GoalDefinition]:
    """Return goals relevant to the given life stage, balanced always last."""
    relevant = [g for g in GOALS.values() if stage_name in g.relevant_stages and g.id != "balanced"]
    balanced = GOALS["balanced"]
    return relevant + [balanced]


def goals_as_dict_list(stage_name: str) -> list[dict[str, Any]]:
    """Return serialisable goal descriptors for the API response."""
    return [
        {
            "id": g.id,
            "label": g.label,
            "description": g.description,
            "enforce_irmaa_guard": g.enforce_irmaa_guard,
            "enforce_aca_guard": g.enforce_aca_guard,
        }
        for g in goals_for_stage(stage_name)
    ]
