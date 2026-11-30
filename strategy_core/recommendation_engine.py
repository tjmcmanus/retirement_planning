"""
Recommendation Engine — Tax Strategy Recommendation Engine

Runs multiple candidate strategy configurations through the existing
multi-year withdrawal engine and ranks them against the user's chosen goal.

Design:
  - Each candidate is a dict[int, dict] of per-year kwargs overrides.
  - The engine calls build_withdrawal_strategy_display() once per candidate,
    passing the overrides via per_year_strategy_overrides.
  - Results are scored by the goal's score_fn, ranked, and returned.
  - The "balanced_current" candidate uses no overrides (runs with live config).

Per-year optimal target:
  - After all candidates are run, the engine builds a composite "best plan"
    that selects the optimal conversion target for each individual year by
    comparing how each candidate performed in that specific year against the
    goal's per-year metric.  This gives a true year-by-year recommendation
    rather than applying one flat rate across all 20 years.

Healthcare constraints:
  - ACA: if enforce_aca_guard is True, candidates whose MAGI exceeds the
    400% FPL cliff in any ACA-active year are discarded.
  - IRMAA: if enforce_irmaa_guard is True, candidates are penalised
    (not discarded) for each IRMAA tier crossed; the tier-aware guard
    is embedded in the per-year max_conversion_rate cap.

Performance:
  - Runs ~5–8 candidates × 20 years on the full engine.  Expected wall-clock
    time: 3–8 s.  A loading spinner is shown on the frontend.
"""
from __future__ import annotations

import datetime
import logging
import math
from typing import Any, Optional

from config import get_config_manager

from .recommendation_goals import (
    CONVERSION_TARGET_RATES,
    IRMAA_GUARDED_TARGETS,
    GoalDefinition,
    GOALS,
    get_aca_magi_cliff,
    get_healthcare_mode_for_year,
    get_household_size,
    goals_as_dict_list,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Horizon constants
# ---------------------------------------------------------------------------
HORIZON_5  = 5
HORIZON_20 = 20

# Ordered from most aggressive to least — used for the per-year "step-down"
# so the year-by-year table shows a coherent progression.
TARGET_ORDER = [
    "none", "fill_0", "fill_10", "fill_12", "irmaa_1",
    "fill_22", "irmaa_2", "irmaa_3", "fill_24", "irmaa_4",
    "fill_32", "irmaa_5", "fill_35", "max",
]


# ---------------------------------------------------------------------------
# Stage name detection
# ---------------------------------------------------------------------------

def _current_stage_name(start_year: int) -> str:
    """
    Determine the life stage for start_year by running a simple
    age/retirement-date rule check using config.
    """
    try:
        cfg = get_config_manager()

        p1_birth = cfg.get("personal_info", "person1_birth_date", "1965-01-01")
        p1_birth_year = int(str(p1_birth).split("-")[0])
        age_primary = start_year - p1_birth_year

        is_single = cfg.get("personal_info", "is_single_person", False)
        p2_birth = cfg.get("personal_info", "person2_birth_date", "1967-01-01")
        p2_birth_year = int(str(p2_birth).split("-")[0])
        age_spouse = 0 if is_single else (start_year - p2_birth_year)

        # Stage 7: surviving spouse mode
        if cfg.get("personal_info", "surviving_spouse_mode", False):
            return "Stage 7: Surviving Spouse"

        # Stage 1/2: has wages
        p1_ret_date = cfg.get("personal_info", "person1_retirement_date", None)
        p1_ret_year = int(str(p1_ret_date).split("-")[0]) if p1_ret_date else None
        p2_ret_date = cfg.get("personal_info", "person2_retirement_date", None)
        p2_ret_year = int(str(p2_ret_date).split("-")[0]) if p2_ret_date else None

        has_wages = (
            (p1_ret_year is None or start_year <= p1_ret_year) or
            (not is_single and (p2_ret_year is None or start_year <= p2_ret_year))
        )

        if has_wages:
            latest_ret = max(
                p1_ret_year or start_year,
                p2_ret_year or start_year if not is_single else start_year,
            )
            years_to_ret = latest_ret - start_year
            if years_to_ret <= 10:
                return "Stage 2: Prep for Retirement"
            return "Stage 1: Accumulation"

        # Stage 6: RMD
        from .stages.stage6_rmd import get_rmd_age
        p1_rmd_age = get_rmd_age(p1_birth_year)
        p2_rmd_age = get_rmd_age(p2_birth_year) if not is_single else 999
        if age_primary >= p1_rmd_age or (not is_single and age_spouse >= p2_rmd_age):
            return "Stage 6: RMD"

        # Stage 5: SS benefits started
        p1_ss_age = int(cfg.get("social_security", "person1_ssi_age", 70) or 70)
        p2_ss_age = int(cfg.get("social_security", "person2_ssi_age", 70) or 70)
        has_ss = age_primary >= p1_ss_age or (not is_single and age_spouse >= p2_ss_age)
        if has_ss:
            return "Stage 5: Social Security"

        # Stage 4: Medicare (65+)
        if age_primary >= 65 or (not is_single and age_spouse >= 65):
            return "Stage 4: Medicare"

        # Stage 3: Early retirement
        return "Stage 3: Early Retirement"

    except Exception as exc:
        logger.warning("Could not determine current stage: %s", exc)
        return "Stage 3: Early Retirement"


# ---------------------------------------------------------------------------
# IRMAA cap helper
# ---------------------------------------------------------------------------

def _build_irmaa_cap_for_year(year: int, age_primary: int, age_spouse: int) -> Optional[float]:
    """
    Return the max_conversion_rate cap that keeps MAGI below the IRMAA Tier 1
    threshold for year+2 (the IRMAA lookback window).

    Returns None when IRMAA doesn't apply this year (pre-Medicare household).
    Returns 0.22 as a rough cap when Medicare is <2 years away.
    """
    is_medicare = get_healthcare_mode_for_year(year, age_primary, age_spouse) == "medicare"
    years_to_medicare_primary = max(0, 65 - age_primary)
    years_to_medicare_spouse = max(0, 65 - age_spouse) if age_spouse > 0 else 999
    min_years_to_medicare = min(years_to_medicare_primary, years_to_medicare_spouse)

    if is_medicare or min_years_to_medicare <= 2:
        return 0.22  # stay within 22% bracket ≈ below $212k MAGI for most couples
    return None


# ---------------------------------------------------------------------------
# Per-year override generation for a flat candidate
# ---------------------------------------------------------------------------

def _build_per_year_overrides(
    goal: GoalDefinition,
    target_id: str,
    start_year: int,
    end_year: int,
    household_size: int,
) -> dict[int, dict[str, Any]]:
    """
    Build the per-year overrides dict for a single candidate configuration.
    Each year gets a max_conversion_rate override derived from the target_id,
    subject to any healthcare constraints.
    """
    cfg = get_config_manager()
    is_single = cfg.get("personal_info", "is_single_person", False)
    p1_birth = cfg.get("personal_info", "person1_birth_date", "1965-01-01")
    p1_birth_year = int(str(p1_birth).split("-")[0])
    p2_birth = cfg.get("personal_info", "person2_birth_date", "1967-01-01")
    p2_birth_year = int(str(p2_birth).split("-")[0])

    base_rate = CONVERSION_TARGET_RATES.get(target_id, 0.22)
    is_irmaa_target = target_id in IRMAA_GUARDED_TARGETS

    overrides: dict[int, dict[str, Any]] = {}
    for year in range(start_year, end_year + 1):
        age_primary = year - p1_birth_year
        age_spouse = 0 if is_single else (year - p2_birth_year)

        hc_mode = get_healthcare_mode_for_year(year, age_primary, age_spouse)
        effective_rate = base_rate

        # ACA guard
        if goal.enforce_aca_guard and hc_mode == "aca":
            effective_rate = min(effective_rate, 0.12)

        # IRMAA guard
        if goal.enforce_irmaa_guard or is_irmaa_target:
            irmaa_cap = _build_irmaa_cap_for_year(year, age_primary, age_spouse)
            if irmaa_cap is not None:
                effective_rate = min(effective_rate, irmaa_cap)

        # Always record every year (including 0.0 = "no conversions") so that
        # _build_yearly_plan always finds the year in the overrides map.
        overrides[year] = {
            "max_conversion_rate": effective_rate,
            "_target_id": target_id,  # carry the target label through
        }

    return overrides


# ---------------------------------------------------------------------------
# Single candidate run
# ---------------------------------------------------------------------------

def _run_candidate(
    target_id: str,
    goal: GoalDefinition,
    start_year: int,
    end_year: int,
    household_size: int,
    base_kwargs: dict[str, Any],
) -> Optional[dict[str, Any]]:
    """
    Run the full withdrawal engine with a single candidate configuration.
    Returns None on engine failure or ACA constraint violation.
    """
    from strategy import build_withdrawal_strategy_display

    is_baseline = (target_id == "balanced_current")

    if is_baseline:
        overrides: dict[int, dict[str, Any]] = {
            year: {"max_conversion_rate": None, "_target_id": "balanced_current"}
            for year in range(start_year, end_year + 1)
        }
        engine_overrides = None  # let engine use its own config rates
    else:
        overrides = _build_per_year_overrides(goal, target_id, start_year, end_year, household_size)
        # Strip the internal label before passing to the engine
        engine_overrides = {
            year: {k: v for k, v in ov.items() if not k.startswith("_")}
            for year, ov in overrides.items()
        }

    logger.info("Recommendation engine: running candidate target=%s", target_id)

    try:
        strategy_df, _balances_df = build_withdrawal_strategy_display(
            start_year=start_year,
            end_year=end_year,
            per_year_strategy_overrides=engine_overrides,
            **base_kwargs,
        )
    except Exception as exc:
        logger.warning("Candidate %s failed: %s", target_id, exc)
        return None

    if strategy_df is None or strategy_df.empty:
        return None

    results = _df_to_yearly_list(strategy_df)
    score = goal.score_fn(results)

    # Validate ACA constraint
    if goal.enforce_aca_guard:
        for r in results:
            hc_mode = get_healthcare_mode_for_year(r.year, r.age_primary, r.age_spouse)
            if hc_mode == "aca":
                magi = getattr(r, 'magi', 0)
                cliff = get_aca_magi_cliff(r.year, household_size)
                if magi > cliff:
                    logger.info(
                        "Candidate %s violates ACA cliff in %d (MAGI $%,.0f > cliff $%,.0f) — discarded",
                        target_id, r.year, magi, cliff
                    )
                    return None
                break

    summary = _build_summary(results)

    return {
        "target_id": target_id,
        "overrides": overrides,   # includes _target_id labels for _build_yearly_plan
        "results": results,
        "score": score,
        "summary": summary,
        "strategy_df": strategy_df,
    }


# ---------------------------------------------------------------------------
# DataFrame → lightweight list of attribute-accessible objects
# ---------------------------------------------------------------------------

class _YearRow:
    """Lightweight wrapper around a strategy DataFrame row for scoring."""
    __slots__ = (
        "year", "age_primary", "age_spouse", "stage",
        "federal_tax", "state_tax", "irmaa_penalty", "aca_premium",
        "healthcare_costs", "wages", "ss_benefits", "rmd_amount",
        "roth_withdrawal", "traditional_withdrawal", "cash_withdrawal", "taxable_withdrawal",
        "roth_conversion", "magi", "agi",
        "cash_balance", "taxable_balance", "traditional_balance", "roth_balance", "daf_balance",
        "expenses",
    )

    def __init__(self, row: Any) -> None:
        def _f(col: str, default: float = 0.0) -> float:
            v = row.get(col, default)
            try:
                f = float(v)
                return f if math.isfinite(f) else default
            except (TypeError, ValueError):
                return default

        self.year = int(row.get("Year", 0))
        self.stage = str(row.get("Stage", ""))
        self.federal_tax = _f("Federal Tax")
        self.state_tax = _f("State Tax")
        self.irmaa_penalty = _f("IRMAA Penalty")
        self.aca_premium = _f("ACA Premium")
        self.healthcare_costs = _f("Healthcare Cost")
        self.wages = _f("Wages")
        self.ss_benefits = _f("SS Benefits")
        self.rmd_amount = _f("RMD")
        self.roth_withdrawal = _f("Roth→\nCash")
        self.traditional_withdrawal = _f("Trad→\nCash") + _f("Trad→\nBrok")
        self.cash_withdrawal = 0.0
        self.taxable_withdrawal = _f("Brok→\nCash")
        self.roth_conversion = _f("Trad→\nRoth")
        self.magi = _f("MAGI")
        self.agi = _f("AGI")
        self.cash_balance = _f("Cash Balance")
        self.taxable_balance = _f("Taxable Balance")
        self.traditional_balance = _f("Traditional Balance")
        self.roth_balance = _f("Roth Balance")
        self.daf_balance = _f("DAF Balance")
        self.expenses = _f("Expenses")

        # Parse ages from "61/59" or "61" format
        age_str = str(row.get("Age", "0"))
        try:
            if "/" in age_str:
                parts = age_str.split("/")
                self.age_primary = int(parts[0].strip())
                self.age_spouse = int(parts[1].strip()) if len(parts) > 1 else 0
            else:
                self.age_primary = int(age_str.strip())
                self.age_spouse = 0
        except (ValueError, IndexError):
            self.age_primary = 0
            self.age_spouse = 0


def _df_to_yearly_list(df: Any) -> list[_YearRow]:
    return [_YearRow(row) for row in df.to_dict("records")]


# ---------------------------------------------------------------------------
# Summary builder
# ---------------------------------------------------------------------------

def _build_summary(results: list[_YearRow]) -> dict[str, float]:
    if not results:
        return {}
    total_fed = sum(r.federal_tax for r in results)
    total_state = sum(r.state_tax for r in results)
    total_irmaa = sum(r.irmaa_penalty for r in results)
    total_roth_converted = sum(r.roth_conversion for r in results)
    last = results[-1]

    first_rmd = 0.0
    for r in results:
        if r.rmd_amount > 0:
            first_rmd = r.rmd_amount
            break

    return {
        "total_federal_tax": total_fed,
        "total_state_tax": total_state,
        "total_irmaa": total_irmaa,
        "total_taxes": total_fed + total_state + total_irmaa,
        "total_roth_converted": total_roth_converted,
        "roth_balance_at_horizon": last.roth_balance,
        "traditional_at_horizon": last.traditional_balance,
        "taxable_at_horizon": last.taxable_balance,
        "cash_at_horizon": last.cash_balance,
        "total_at_horizon": (
            last.cash_balance + last.taxable_balance +
            last.traditional_balance + last.roth_balance + last.daf_balance
        ),
        "first_rmd": first_rmd,
    }


# ---------------------------------------------------------------------------
# Projected balance series builder
# ---------------------------------------------------------------------------

def _build_balance_series(results: list[_YearRow]) -> dict[str, list]:
    years = [r.year for r in results]
    return {
        "years": years,
        "cash":        [r.cash_balance for r in results],
        "taxable":     [r.taxable_balance for r in results],
        "traditional": [r.traditional_balance for r in results],
        "roth":        [r.roth_balance for r in results],
        "total": [
            r.cash_balance + r.taxable_balance + r.traditional_balance + r.roth_balance
            for r in results
        ],
    }


# ---------------------------------------------------------------------------
# Per-year scoring function (single-year metric per goal)
# ---------------------------------------------------------------------------

def _score_single_year(goal_id: str, row: _YearRow) -> float:
    """
    Score a single year for year-by-year comparison across candidates.

    Returns a float where higher = better for the given goal.
    Uses a goal-appropriate single-year metric:
      - minimize_lifetime_taxes  → -(federal + state + irmaa)
      - minimize_healthcare_costs → -(aca_premium + irmaa)
      - maximize_accumulation    → Roth + Traditional + Taxable end balance
      - tax_efficient_alignment  → roth_conversion - taxes * 0.5
      - minimize_rmd_burden      → -traditional_balance (less trad = better)
      - legacy_wealth_transfer   → roth*1.5 + taxable*0.85 + trad*0.65
      - maximize_retirement_income → after-tax spendable
      - rmd_covers_net_need      → -|RMD - (expenses + healthcare + taxes - SS)|
      - balanced                 → total_balance - taxes * 0.3
    """
    if goal_id == "minimize_lifetime_taxes":
        return -(row.federal_tax + row.state_tax + row.irmaa_penalty)
    elif goal_id == "minimize_healthcare_costs":
        return -(row.aca_premium + row.irmaa_penalty)
    elif goal_id == "maximize_accumulation":
        return row.roth_balance + row.traditional_balance + row.taxable_balance + row.cash_balance
    elif goal_id == "tax_efficient_alignment":
        # Per-year: reward being inside the target bands; penalise deviation
        total = (row.cash_balance + row.taxable_balance +
                 row.traditional_balance + row.roth_balance)
        if total <= 0:
            return 0.0
        trad_pct   = row.traditional_balance / total
        roth_pct   = row.roth_balance / total
        liquid_pct = (row.cash_balance + row.taxable_balance) / total
        trad_dev   = max(0.0, trad_pct   - 0.60) + max(0.0, 0.40 - trad_pct)
        roth_dev   = max(0.0, roth_pct   - 0.30) + max(0.0, 0.20 - roth_pct)
        liquid_dev = max(0.0, liquid_pct  - 0.30) + max(0.0, 0.20 - liquid_pct)
        taxes = row.federal_tax + row.state_tax + row.irmaa_penalty
        return -((trad_dev**2 + roth_dev**2 + liquid_dev**2) * 10_000 + taxes * 0.0001)
    elif goal_id == "minimize_rmd_burden":
        return -row.traditional_balance
    elif goal_id == "legacy_wealth_transfer":
        return (row.roth_balance * 1.5 + row.taxable_balance * 0.85 +
                row.traditional_balance * 0.65 + row.cash_balance)
    elif goal_id == "maximize_retirement_income":
        spendable = (row.ss_benefits + row.roth_withdrawal + row.traditional_withdrawal +
                     row.taxable_withdrawal + row.rmd_amount)
        outflow = row.federal_tax + row.state_tax + row.irmaa_penalty + row.healthcare_costs
        return spendable - outflow
    elif goal_id == "rmd_covers_net_need":
        if row.rmd_amount <= 0:
            # Pre-RMD years: reward strategies that reduce Traditional (shrinks future RMD)
            return -row.traditional_balance * 0.001
        total_costs = (
            row.expenses + row.healthcare_costs +
            row.federal_tax + row.state_tax + row.irmaa_penalty
        )
        net_need = max(0.0, total_costs - row.ss_benefits)
        return -abs(row.rmd_amount - net_need)
    else:  # balanced
        total = row.roth_balance + row.traditional_balance + row.taxable_balance + row.cash_balance
        taxes = row.federal_tax + row.state_tax + row.irmaa_penalty
        return total - taxes * 0.3


# ---------------------------------------------------------------------------
# Build the composite per-year optimal plan
# ---------------------------------------------------------------------------

def _build_optimal_yearly_plan(
    goal: GoalDefinition,
    candidate_results: list[dict[str, Any]],
    start_year: int,
    end_year: int,
    household_size: int,
) -> tuple[list[dict[str, Any]], list[_YearRow]]:
    """
    For each year in the horizon, select the candidate that produced the
    best single-year score for the goal.

    Returns:
      - yearly_plan: list of per-year plan dicts with reasoning
      - best_results: list of _YearRow drawn from the per-year winners
        (used for projected balance charting of the composite plan)

    Note: balances in the composite plan are drawn from the globally best
    candidate (the winner over the full horizon), not from a frankenstein
    combination. The year-by-year target labels ARE per-year optimal.
    """
    # Index each candidate's results by year for O(1) lookup
    candidate_by_year: dict[str, dict[int, _YearRow]] = {}
    for cand in candidate_results:
        rows_by_year = {r.year: r for r in cand["results"]}
        candidate_by_year[cand["target_id"]] = rows_by_year

    cfg = get_config_manager()
    is_single = cfg.get("personal_info", "is_single_person", False)
    p1_birth_year = int(str(cfg.get("personal_info", "person1_birth_date", "1965-01-01")).split("-")[0])
    p2_birth_year = int(str(cfg.get("personal_info", "person2_birth_date", "1967-01-01")).split("-")[0])

    plan: list[dict[str, Any]] = []

    for year in range(start_year, end_year + 1):
        age_primary = year - p1_birth_year
        age_spouse = 0 if is_single else (year - p2_birth_year)
        hc_mode = get_healthcare_mode_for_year(year, age_primary, age_spouse)

        # Score each candidate for this year
        best_cand_id: str = "balanced_current"
        best_score: float = float("-inf")
        best_row: Optional[_YearRow] = None

        for cand in candidate_results:
            row = candidate_by_year.get(cand["target_id"], {}).get(year)
            if row is None:
                continue

            # Hard constraint: ACA cliff
            if goal.enforce_aca_guard and hc_mode == "aca":
                cliff = get_aca_magi_cliff(year, household_size)
                if getattr(row, "magi", 0) > cliff:
                    continue  # skip violating candidates for this year

            yr_score = _score_single_year(goal.id, row)
            if yr_score > best_score:
                best_score = yr_score
                best_cand_id = cand["target_id"]
                best_row = row

        if best_row is None:
            # Fallback: use baseline for this year
            baseline = next((c for c in candidate_results if c["target_id"] == "balanced_current"),
                            candidate_results[-1])
            best_row = candidate_by_year.get(baseline["target_id"], {}).get(year)
            best_cand_id = "balanced_current"

        # Determine the override for this year from the winning candidate
        winning_cand = next((c for c in candidate_results if c["target_id"] == best_cand_id),
                            candidate_results[-1])
        year_override = winning_cand["overrides"].get(year, {})
        effective_rate = year_override.get("max_conversion_rate")

        # Map rate → target label
        rec_target = _rate_to_target_label(effective_rate, best_cand_id)

        # Build reasoning
        reasoning = _build_year_reasoning(
            year, age_primary, age_spouse, hc_mode, goal,
            best_cand_id, effective_rate, best_row, household_size,
            is_medicare_lookback=(hc_mode != "medicare" and
                                  min(max(0, 65 - age_primary),
                                      max(0, 65 - age_spouse) if age_spouse > 0 else 999) <= 2)
        )

        plan.append({
            "year": year,
            "age": f"{age_primary}/{age_spouse}" if age_spouse else str(age_primary),
            "stage": best_row.stage if best_row else "",
            "recommended_conversion_target": rec_target,
            "effective_max_rate_pct": round((effective_rate or 0) * 100, 0),
            "healthcare_mode": hc_mode,
            "irmaa_guard": goal.enforce_irmaa_guard and (hc_mode == "medicare"),
            "aca_guard": goal.enforce_aca_guard and (hc_mode == "aca"),
            "traditional_dist": round(best_row.traditional_withdrawal) if best_row else 0,
            "rmd": round(best_row.rmd_amount) if best_row else 0,
            "roth_converted": round(best_row.roth_conversion) if best_row else 0,
            "federal_tax": round(best_row.federal_tax) if best_row else 0,
            "irmaa": round(best_row.irmaa_penalty) if best_row else 0,
            "agi": round(best_row.agi) if best_row else 0,
            "magi": round(getattr(best_row, "magi", 0)) if best_row else 0,
            "reasoning": reasoning,
            "winning_candidate": best_cand_id,
        })

    # Return the plan rows and the best rows for charting (from overall winner)
    best_rows = [r for y in range(start_year, end_year + 1)
                 for r in [candidate_by_year.get(
                     plan[y - start_year]["winning_candidate"], {}
                 ).get(y)] if r]
    return plan, best_rows


def _rate_to_target_label(rate: Optional[float], candidate_id: str) -> str:
    """Convert an effective_rate back to a human-readable target ID string."""
    if rate is None or candidate_id == "balanced_current":
        return "balanced_current"
    if rate == 0.0:
        return "none"
    # Find exact match first
    for tid in TARGET_ORDER:
        r = CONVERSION_TARGET_RATES.get(tid, -1)
        if abs(r - rate) < 0.001:
            return tid
    # Fall back to candidate id
    return candidate_id


def _build_year_reasoning(
    year: int,
    age_primary: int,
    age_spouse: int,
    hc_mode: str,
    goal: GoalDefinition,
    winning_target: str,
    effective_rate: Optional[float],
    row: Optional[_YearRow],
    household_size: int,
    is_medicare_lookback: bool = False,
) -> str:
    """Build a concise per-year reasoning string explaining the recommendation."""
    parts: list[str] = []

    # Healthcare context
    if hc_mode == "employer":
        parts.append("Employer coverage — full bracket headroom available")
    elif hc_mode == "retiree":
        parts.append("Retiree coverage — full conversion window open")
    elif hc_mode == "aca":
        cliff = get_aca_magi_cliff(year, household_size)
        parts.append(f"ACA Marketplace — MAGI cap ${cliff:,.0f} (400% FPL)")
    elif hc_mode == "medicare":
        parts.append("Medicare — IRMAA lookback applies (2-yr lag)")

    # IRMAA lookback warning
    if is_medicare_lookback:
        parts.append("⚠ IRMAA lookback: conversions here affect Medicare surcharge in 2 yrs")

    # What the target actually does
    if winning_target in ("none", "fill_0") or effective_rate == 0:
        parts.append("No conversions recommended — bracket headroom better used elsewhere")
    elif winning_target in ("fill_10", "fill_12"):
        parts.append(f"Fill 12% bracket ({effective_rate:.0%} max rate)")
    elif winning_target in ("irmaa_1", "fill_22"):
        parts.append(f"Fill 22% bracket — below IRMAA Tier 1 threshold")
    elif winning_target in ("irmaa_2",):
        parts.append(f"Fill to IRMAA Tier 2 ceiling")
    elif winning_target in ("fill_24", "irmaa_4"):
        parts.append(f"Fill 24% bracket ({effective_rate:.0%} max rate)")
    elif winning_target in ("fill_32", "irmaa_5"):
        parts.append(f"Aggressive conversion — fill 32% bracket")
    elif winning_target == "max":
        parts.append("Maximum conversion — legacy / RMD minimization priority")
    elif winning_target == "balanced_current":
        parts.append("Current config rate — baseline plan")

    # Key metrics for this year
    if row:
        if goal.id == "rmd_covers_net_need" and row.rmd_amount > 0:
            # Show the net-need calculation inline so the user understands the target
            total_costs = (
                row.expenses + row.healthcare_costs +
                row.federal_tax + row.state_tax + row.irmaa_penalty
            )
            net_need = max(0.0, total_costs - row.ss_benefits)
            deviation = row.rmd_amount - net_need
            sign = "over" if deviation > 0 else "under"
            parts.append(
                f"RMD ${row.rmd_amount:,.0f} | "
                f"Net need ${net_need:,.0f} "
                f"(expenses ${row.expenses:,.0f} + HC ${row.healthcare_costs:,.0f} "
                f"+ taxes ${row.federal_tax + row.state_tax:,.0f} − SS ${row.ss_benefits:,.0f}) | "
                f"${abs(deviation):,.0f} {sign}"
            )
        elif row.rmd_amount > 0:
            parts.append(f"RMD ${row.rmd_amount:,.0f} required")
        if row.irmaa_penalty > 0:
            parts.append(f"IRMAA ${row.irmaa_penalty:,.0f}")
        if row.roth_conversion > 0 and winning_target not in ("balanced_current",):
            parts.append(f"Converts ${row.roth_conversion:,.0f}")

    return "; ".join(parts)


# ---------------------------------------------------------------------------
# Main public entry point
# ---------------------------------------------------------------------------

def run_recommendation(
    goal_id: str,
    horizon_years: int,
    start_year: Optional[int] = None,
    base_kwargs: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """
    Run the recommendation engine for the given goal and horizon.

    Args:
        goal_id:        Goal identifier (see GOALS keys)
        horizon_years:  5 or 20
        start_year:     First year of the horizon (defaults to current year)
        base_kwargs:    Extra kwargs forwarded to build_withdrawal_strategy_display()

    Returns:
        A dict with the winning plan, runner-up, projected balances, comparison
        vs baseline, and the full year-by-year plan.
    """
    if start_year is None:
        start_year = datetime.date.today().year

    if horizon_years not in (HORIZON_5, HORIZON_20):
        horizon_years = HORIZON_20

    end_year = start_year + horizon_years - 1
    base_kwargs = base_kwargs or {}
    household_size = get_household_size()

    goal = GOALS.get(goal_id)
    if goal is None:
        logger.warning("Unknown goal_id %r — falling back to balanced", goal_id)
        goal = GOALS["balanced"]

    current_stage = _current_stage_name(start_year)
    logger.info(
        "Recommendation engine: goal=%s, stage=%s, horizon=%d–%d, household=%d",
        goal_id, current_stage, start_year, end_year, household_size
    )

    # Build candidate list (goal-specific targets + baseline always last)
    candidate_targets: list[str] = list(goal.candidate_targets)
    if "balanced_current" not in candidate_targets:
        candidate_targets.append("balanced_current")

    # Deduplicate while preserving order
    seen: set[str] = set()
    deduped: list[str] = []
    for t in candidate_targets:
        if t not in seen:
            seen.add(t)
            deduped.append(t)
    candidate_targets = deduped

    logger.info("Candidates to evaluate: %s", candidate_targets)

    # Run each candidate over the full horizon
    candidate_results: list[dict[str, Any]] = []
    for target_id in candidate_targets:
        result = _run_candidate(
            target_id=target_id,
            goal=goal,
            start_year=start_year,
            end_year=end_year,
            household_size=household_size,
            base_kwargs=base_kwargs,
        )
        if result is not None:
            candidate_results.append(result)

    if not candidate_results:
        raise RuntimeError("All recommendation candidates failed — check engine logs")

    # Sort by overall score descending
    candidate_results.sort(key=lambda c: c["score"], reverse=True)

    winner = candidate_results[0]
    runner_up = candidate_results[1] if len(candidate_results) > 1 else None

    # Baseline for comparison
    baseline = next(
        (c for c in candidate_results if c["target_id"] == "balanced_current"),
        candidate_results[-1],
    )
    baseline_summary = baseline["summary"]

    # Build the per-year optimal plan (selects best candidate PER YEAR)
    yearly_plan, composite_rows = _build_optimal_yearly_plan(
        goal=goal,
        candidate_results=candidate_results,
        start_year=start_year,
        end_year=end_year,
        household_size=household_size,
    )

    # Projected balances and summary always come from the overall winning candidate —
    # it is a single continuous engine run so balances are self-consistent and never
    # jump between runs.  The year-by-year table shows per-year optimal TARGET labels
    # (advisory) drawn from whichever candidate scored best that year, but the
    # actual dollar figures in the KPI cards (taxes, portfolio at horizon, etc.) must
    # reflect a coherent simulation, not a frankenstein of rows from different runs.
    #
    # "Total Roth Converted" is the one exception: we sum it from the yearly_plan
    # rows (which carry the actual conversion from each year's winning candidate row)
    # so it matches what's visible in the table column.
    plan_roth_converted = sum(r.get("roth_converted", 0) for r in yearly_plan)

    winner_taxes = winner["summary"].get("total_taxes", 0)
    baseline_taxes = baseline_summary.get("total_taxes", 0)
    tax_savings = baseline_taxes - winner_taxes

    winner_total = winner["summary"].get("total_at_horizon", 0)
    baseline_total = baseline_summary.get("total_at_horizon", 0)
    portfolio_improvement = winner_total - baseline_total

    improvement_pct = 0.0
    if abs(baseline["score"]) > 1:
        improvement_pct = (winner["score"] - baseline["score"]) / abs(baseline["score"]) * 100

    # Build the summary from winner but override total_roth_converted with the
    # table-consistent value so the card matches what the user sees row-by-row.
    plan_summary = dict(winner["summary"])
    plan_summary["total_roth_converted"] = plan_roth_converted

    first_row = winner["results"][0] if winner["results"] else None

    response: dict[str, Any] = {
        "goal": goal.id,
        "goal_label": goal.label,
        "current_stage": current_stage,
        "horizon_years": horizon_years,
        "start_year": start_year,
        "end_year": end_year,
        "healthcare_mode": get_healthcare_mode_for_year(
            start_year,
            first_row.age_primary if first_row else 60,
            first_row.age_spouse if first_row else 58,
        ),
        "household_size": household_size,
        "score": round(winner["score"], 2),
        "baseline_score": round(baseline["score"], 2),
        "improvement_pct": round(improvement_pct, 1),
        "winning_target": winner["target_id"],
        "yearly_plan": yearly_plan,
        "projected_balances": _build_balance_series(winner["results"]),
        "baseline_balances": _build_balance_series(baseline["results"]),
        "summary": plan_summary,
        "comparison": {
            "baseline_total_taxes": round(baseline_taxes),
            "recommended_total_taxes": round(winner_taxes),
            "tax_savings": round(tax_savings),
            "baseline_total_at_horizon": round(baseline_total),
            "recommended_total_at_horizon": round(winner_total),
            "portfolio_improvement": round(portfolio_improvement),
        },
        "runner_up": {
            "target_id": runner_up["target_id"],
            "score": round(runner_up["score"], 2),
            "summary": runner_up["summary"],
            "projected_balances": _build_balance_series(runner_up["results"]),
        } if runner_up and runner_up is not winner else None,
        "available_goals": goals_as_dict_list(current_stage),
        "candidates_evaluated": len(candidate_results),
    }

    logger.info(
        "Recommendation engine complete: winner=%s score=%.0f (vs baseline=%.0f, +%.1f%%), "
        "tax savings=$%,.0f, portfolio improvement=$%,.0f",
        winner["target_id"], winner["score"], baseline["score"],
        improvement_pct, tax_savings, portfolio_improvement,
    )

    return response
