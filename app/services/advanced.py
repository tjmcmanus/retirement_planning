"""Streamlit-free service for the Advanced Strategy Tools page.

Ports ``pages/8_advanced_strategies.py``. The calculators already live in
Streamlit-free modules (``advanced_strategies``, ``betr_roth_conversion``,
``calculations``); this module wraps them with JSON-safe results and ports the
Tax Planner, whose logic was inline in the page.

Inputs the Streamlit widgets collected but never passed to a calculator
(mega-backdoor income/after-tax/filing, NUA other assets/age/state rate/growth,
QCD state rate, SEPP life expectancy/filing/state rate, harvesting
cap-gains/carryforward/harvest %) are not accepted here.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import logging
import math
from typing import Any, cast

import numpy as np
import pandas as pd

from advanced_strategies import (
    SEPP_METHODS,
    build_multi_year_loss_harvesting_plan,
    build_rolling_tax_window,
    calculate_backdoor_roth,
    calculate_mega_backdoor_roth,
    calculate_nua_analysis,
    calculate_qbi_deduction_full,
    calculate_qcd_optimization,
    calculate_sepp,
)
from betr_roth_conversion import BETRInputs, calculate_betr
from salt_cap import salt_cap_for
from calculations import (
    _CONTRIBUTION_LIMITS,
    calc_roth_conversions,
    calc_roth_conversions_tax,
    calculate_atm,
    calculate_cap_gains,
    calculate_taxable_income,
    get_std_deduction_by_year,
    getlower_atm_amount_n_deduction,
    getUpperIncomeRate,
)
from load_data import (
    get_atm_costs,
    get_cap_gains_brackets,
    get_income_tax_brackets,
    get_medicare_costs,
    get_std_deduction,
    load_ssi_data,
)

logger = logging.getLogger(__name__)

FILING_STATUSES = ["married_filing_jointly", "single"]
HEADROOM_RATES = [10, 12, 22, 24, 32, 35, 37]
MIN_PLANNER_YEAR = 2023
STATE_TAX_RATE = 0.03          # the Tax Planner's flat state estimate
QBI_SAVINGS_RATE = 0.24        # the QBI tab's "estimated savings" assumption


# ---------------------------------------------------------------------------
# Serialisation
# ---------------------------------------------------------------------------

def _clean(v: Any) -> Any:
    """Recursively convert dataclasses / numpy / NaN into JSON-safe values (dict keys become str)."""
    if dataclasses.is_dataclass(v) and not isinstance(v, type):
        return _clean(dataclasses.asdict(v))
    if isinstance(v, dict):
        return {str(k): _clean(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_clean(x) for x in v]
    if isinstance(v, (np.bool_, bool)):
        return bool(v)
    if isinstance(v, np.integer):
        return int(v)
    if isinstance(v, (float, np.floating)):
        f = float(v)
        return None if math.isnan(f) or math.isinf(f) else f
    return v


# ---------------------------------------------------------------------------
# Meta
# ---------------------------------------------------------------------------

def _balances() -> dict[str, float]:
    """Latest cash / traditional / Roth / taxable balances from the net worth history."""
    zero = {"cash": 0.0, "traditional": 0.0, "roth": 0.0, "taxable": 0.0}
    try:
        from app.services import networth

        nw = networth.load_networth_history()
        if nw.empty:
            return zero
        last = nw.iloc[-1]
        return {
            "cash": float(last["cash"]),
            "traditional": float(last["tax_deferred"]),
            "roth": float(last["tax_free"]),
            "taxable": float(last["taxable"]),
        }
    except Exception:
        logger.warning("Could not load balances for the Tax Planner", exc_info=True)
        return zero


def _planner_years() -> list[int]:
    df = pd.read_csv("income_rates.csv")
    return [int(y) for y in sorted(df["year"].unique().tolist()) if y >= MIN_PLANNER_YEAR]


def _ss_benefits(year: int) -> float:
    """Annual Social Security benefits for the tax year, summed over everyone in the ssincome.csv schedule."""
    df = load_ssi_data()
    return float(df.loc[df["year"] == year, "monthly_benefit"].sum()) * 12


IRMAA_LOOKBACK_YEARS = 2   # Medicare premiums in year N are priced off the MAGI of year N-2


def _irmaa_pricing_year(tax_year: int) -> int:
    """The year whose Medicare premiums this tax year's MAGI sets (tax year + 2, capped at the last year in the table)."""
    target = tax_year + IRMAA_LOOKBACK_YEARS
    return min(target, int(pd.read_csv("irmaa.csv")["year"].max()))


def _irmaa_limits(tax_year: int) -> list[float]:
    """Upper MAGI limit of every IRMAA tier that has a higher tier above it (the top tier has no real limit),
    from the table of the year this tax year's MAGI will be priced in."""
    uppers = sorted(float(u) for u in get_medicare_costs(_irmaa_pricing_year(tax_year))["upper"])
    return uppers[:-1]


def _irmaa_surcharge(magi: float, irmaadf: pd.DataFrame, people: int) -> float:
    """Annual IRMAA surcharge: what the MAGI's tier costs above the base (lowest) tier, Part B plus the Part D
    adjustment, for each person on Medicare. Zero in the lowest tier."""
    if people <= 0 or irmaadf.empty:
        return 0.0
    df = irmaadf.sort_values("lower")
    base_b = float(df["part_b_monthly"].iloc[0])
    tier = df[(df["lower"] <= magi) & (magi <= df["upper"])]
    row = tier.iloc[0] if not tier.empty else df.iloc[-1]
    monthly = (float(row["part_b_monthly"]) - base_b) + float(row["part_d_irmaa_monthly"])
    return max(0.0, monthly) * 12 * people


def _people_on_medicare(year: int) -> int:
    """How many registered people are on Medicare in ``year``: birth year + their Medicare start age <= year."""
    from config import get_config_manager

    cfg = get_config_manager()
    people = ["person1"] if cfg.get("personal_info", "is_single_person", False) else ["person1", "person2"]
    return sum(
        1 for person in people
        if cfg.birth_year(person) + int(cfg.get("healthcare", f"{person}_medicare_start_age", 65)) <= year
    )


def _irmaa_relevant_years(years: list[int]) -> set[int]:
    """Tax years whose MAGI will set someone's Medicare premiums (someone is on Medicare two years later)."""
    return {y for y in years if _people_on_medicare(y + IRMAA_LOOKBACK_YEARS) > 0}


def meta() -> dict[str, Any]:
    from config import get_config_manager

    this_year = dt.date.today().year
    years = _planner_years()
    irmaa_years = _irmaa_relevant_years(years)
    return {
        "current_year": this_year,
        "planner_years": years,
        "default_planner_year": this_year if this_year in years else (years[0] if years else this_year),
        "filing_status": get_config_manager().get_filing_status(),
        "filing_statuses": FILING_STATUSES,
        "headroom_rates": HEADROOM_RATES,
        "irmaa_limits": {str(y): (_irmaa_limits(y) if y in irmaa_years else []) for y in years},
        "sepp_methods": list(SEPP_METHODS),
        "balances": _balances(),
    }


# ---------------------------------------------------------------------------
# Tax Planner (port of the inline logic in the page)
# ---------------------------------------------------------------------------

def _metric(
    label: str, value: float, kind: str = "money", delta: float | None = None, group: str | None = None,
) -> dict[str, Any]:
    """``group`` is an optional sub-heading; the page prints it above the first metric of each run of equal groups."""
    return {"label": label, "value": value, "kind": kind, "delta": delta, "group": group}


def _row(label: str, value: float | None = None, *, kind: str = "money0", sign: str = "", text: str | None = None,
         badge: tuple[str, str] | None = None, note: str | None = None, indent: bool = False, tone: str | None = None,
         deduct: bool = False, bold: bool = False, emph: str | None = None) -> dict[str, Any]:
    """One row of the Tax Summary. ``tone`` (good/info/warn) colours the row, ``deduct`` the amount in red, ``emph`` is
    "total" (AGI, taxable income, total burden) or "tax" (a tax line); ``sign`` is shown before the amount."""
    return {"label": label, "value": value, "kind": kind, "sign": sign, "text": text, "note": note, "indent": indent,
            "badge": {"text": badge[0], "cls": badge[1]} if badge else None,
            "tone": tone, "deduct": deduct, "bold": bold, "emph": emph}


# "Taxes Owed" metrics that are already rows of the Tax Summary; everything else is shown as planning metrics.
_FORM_COVERED_METRICS = {
    "Income Tax", "Quarterly Fed", "State Tax", "Quarterly State", "DAF", "Cash Contributions",
    "LT Cap Gains Tax", "Net Investment Income Tax",
}


def tax_planner(
    *,
    wages: float,
    trad_dist: float,
    interest: float,
    ltcg: float,
    stcg: float,
    year: int,
    maxdaf: str,
    charitable: float,
    headroom_pct: int,
    daf_type: str,
    roth_amount: float,
    prepaid: float,
    balances: dict[str, float] | None = None,
    irmaa_limit: float | None = None,
    tax_exempt_dividends: float = 0.0,
    ordinary_dividends: float = 0.0,
    qualified_dividends: float = 0.0,
    cash_contributions: float = 0.0,
    other_itemized: float = 0.0,
    prepaid_state: float = 0.0,
    ira_basis: float = 0.0,
    ira_balance: float = 0.0,
) -> dict[str, Any]:
    """Single-year projection. ``balances`` overrides the net worth lookup (used by tests).

    ``irmaa_limit`` replaces the Max Conversion Rate target: when roth_amount is 0, conversions fill up to
    that IRMAA tier limit instead of a tax bracket. IRMAA is based on MAGI, so it is measured on gross income
    (before the standard deduction) including long-term gains and tax-exempt dividends.

    Income types: interest and ``ordinary_dividends`` are ordinary income. ``ltcg`` and ``qualified_dividends`` are in
    AGI but taxed at the preferential capital-gains rates, stacked on top of ordinary income. ``tax_exempt_dividends``
    (e.g. municipal bond fund dividends) are not part of AGI or taxable income, but are added back to get MAGI, which is
    what IRMAA is based on, and count toward the Social Security combined income.

    Deductions: AGI is computed once from all income (ordinary + preferential + taxable Social Security + the
    conversion). The deduction is the larger of the standard deduction and the itemized total (DAF + ``cash_contributions``
    + ``other_itemized``). It comes off ordinary income first; any left over reduces the preferential income, which is then
    taxed on top of the ordinary taxable income. Charitable limits are percentages of that AGI (IRC 170(b)): cash gifts
    60%, DAF 60% if cash or 30% if appreciated securities, and the two together at most 60%. A gift over its limit is
    still made; the deduction is capped and the excess carries forward.

    Social Security for ``year`` comes from ``ssincome.csv``; its taxable part (IRS combined-income formula, which
    depends on the conversion) is included in AGI.

    State tax is a flat ``STATE_TAX_RATE`` estimate. ``prepaid_state`` (estimated state tax already paid) works like
    ``prepaid`` does for federal: it reduces the State Tax still owed, the quarterly state payment and the cash used,
    but not the total tax liability behind the effective rate. The full-year estimate plus the property tax from
    Settings is also an itemized deduction (Schedule A line 5, capped by ``salt_cap_for`` at the year's MAGI-phased-out cap).

    ``ira_basis`` is the after-tax (nondeductible) basis in the traditional IRAs. Form 8606 pro-rata rule: the share of
    every distribution and conversion that is basis, ``ira_basis / traditional IRA balance``, is not taxed. The
    denominator is ``ira_balance`` (IRA/SEP/SIMPLE only, no 401(k)) when given, else the net worth snapshot's whole
    tax-deferred balance. Converting the
    whole balance therefore makes the taxable part gross - basis; a partial conversion spreads the basis over the whole
    balance. ``trad_dist`` and ``roth_amount`` are gross amounts; the taxable part is what enters AGI, and the basis
    left over carries forward.

    Besides the metric ``columns``, the result has a ``summary``: the Tax Summary rows (income, deductions, Schedule A,
    Form 8606 basis, taxes), plus the planning metrics that are not rows of it.
    """
    from config import get_config_manager

    cg_income_st = stcg
    interest_income = interest + ordinary_dividends            # ordinary, whatever the source

    # IRS §1211(b): net capital losses can only offset ordinary income up to $3,000/year.
    # Any excess carries forward to the next year. Apply the cap before all downstream calcs.
    _ANNUAL_LOSS_CAP = -3_000.0
    if ltcg < _ANNUAL_LOSS_CAP:
        lt_loss_carryforward = ltcg - _ANNUAL_LOSS_CAP   # negative remainder to carry forward
        cg_income_lt = _ANNUAL_LOSS_CAP
    else:
        lt_loss_carryforward = 0.0
        cg_income_lt = ltcg

    preferential = cg_income_lt + qualified_dividends          # taxed at the capital-gains rates
    daf1, pd_tax_amount = charitable, prepaid
    irmaa_year = _irmaa_pricing_year(year)          # this year's MAGI sets the premiums of this year (tax year + 2)
    people = _people_on_medicare(year + IRMAA_LOOKBACK_YEARS)
    headroom_rate = headroom_pct / 100
    state_tax = (wages + preferential + cg_income_st + interest_income) * STATE_TAX_RATE
    state_tax_due = state_tax - prepaid_state
    property_tax = float(get_config_manager().get("expenses", "living_expenses", {}).get("property_tax", 0) or 0)
    salt_total = max(0.0, state_tax) + max(0.0, property_tax)
    bal = balances if balances is not None else _balances()
    cash_value, trad_value = bal["cash"], bal["traditional"]
    roth_value, taxable_value = bal["roth"], bal["taxable"]
    ira_denominator = ira_balance if ira_balance > 0 else trad_value        # Form 8606 line 6: traditional IRAs only
    if ira_basis > 0 and ira_basis >= ira_denominator:
        raise ValueError(f"IRA basis must be less than the traditional IRA balance of {ira_denominator:,.0f}")
    basis_ratio = max(0.0, ira_basis) / ira_denominator if ira_basis > 0 else 0.0     # Form 8606 line 10: the tax-free share
    deferred_dist = trad_dist * (1 - basis_ratio)           # the taxable parts: everything below taxes these
    roth_taxable_in = roth_amount * (1 - basis_ratio)

    try:
        filing_status = get_config_manager().get_filing_status()
        taxratedf = cast(pd.DataFrame, get_income_tax_brackets(year))
        cgdf = cast(pd.DataFrame, get_cap_gains_brackets(year))
        irmaadf = get_medicare_costs(irmaa_year)
        stddectdf = get_std_deduction(year, filing_status)
        atmdf = get_atm_costs(year)
    except Exception as exc:
        raise ValueError(f"Error loading tax data: {exc}") from exc

    ss_benefits = _ss_benefits(year)
    ordinary_wo_ss = deferred_dist + wages + cg_income_st + interest_income   # ordinary, before Social Security and the conversion
    other_income = ordinary_wo_ss + preferential                              # all AGI items besides SS and the conversion

    if daf_type not in _CONTRIBUTION_LIMITS:
        raise ValueError(f"Unsupported DAF contribution type {daf_type!r}")
    cash_pct = _CONTRIBUTION_LIMITS["cash"][0]
    daf_pct = _CONTRIBUTION_LIMITS[daf_type][0]
    std_deduction = float(stddectdf["deduction"].iloc[0]) if not stddectdf.empty else 0.0

    def _taxable_ss(conv: float) -> float:
        """IRS combined-income formula (Pub. 915); combined income counts tax-exempt dividends."""
        if ss_benefits <= 0:
            return 0.0
        from strategy import calculate_ss_taxable_amount
        return calculate_ss_taxable_amount(ss_benefits, other_income + conv + tax_exempt_dividends, filing_status)

    def _deductions(agi_value: float) -> dict[str, float]:
        """Charitable limits and the deduction taken at this AGI (itemize only when it beats the standard deduction)."""
        base = max(0.0, agi_value)
        salt_cap = salt_cap_for(agi_value + tax_exempt_dividends, year, filing_status)      # MAGI-based cap
        salt_ded = min(salt_cap, salt_total)
        cash_cap = cash_pct * base
        cash_ded = min(max(0.0, cash_contributions), cash_cap)
        daf_cap = max(0.0, min(daf_pct * base, cash_cap - cash_ded))      # cash + DAF together stay within 60%
        daf_gift = daf_cap if maxdaf == "Y" else max(0.0, daf1)
        daf_ded = min(daf_gift, daf_cap)
        itemized = daf_ded + cash_ded + max(0.0, other_itemized) + salt_ded
        return {"daf_gift": daf_gift, "daf_cap": daf_cap, "daf_ded": daf_ded, "cash_ded": cash_ded, "salt": salt_ded,
                "salt_cap": salt_cap,
                "itemized": itemized, "deduction": max(std_deduction, itemized)}

    def _taxable_split(ordinary_gross: float, preferential_gross: float, deduction: float) -> tuple[float, float]:
        """(ordinary taxable, preferential taxable): the deduction absorbs ordinary income first, then what is left over
        reduces the preferential income."""
        ordinary_gross = max(0.0, ordinary_gross)
        return max(0.0, ordinary_gross - deduction), max(0.0, preferential_gross - max(0.0, deduction - ordinary_gross))

    # Taxable Social Security, the auto-sized conversion and the AGI-based deduction all depend on each other, so iterate.
    # Averaging old and new guesses makes oscillation die out fast.
    atm_cap: float | None = None
    try:
        atm_lower, atm_deduction = getlower_atm_amount_n_deduction(None, atmdf)
        get_std_deduction_by_year(year)
        atm_cap = atm_lower + atm_deduction
    except Exception:
        pass

    conv_est = roth_taxable_in if roth_amount > 0 else 0.0
    taxable_ss = _taxable_ss(conv_est)
    for _ in range(100):
        warnings: list[str] = []

        # Base ordinary taxable income (before the conversion), with the deduction as it stands once converted.
        d = _deductions(other_income + taxable_ss + conv_est)
        taxable_ord, _pref = _taxable_split(ordinary_wo_ss + taxable_ss, preferential, d["deduction"])

        try:
            result = calculate_taxable_income(taxable_ord, taxratedf)
            taxable_income, maxrate, uppermax = result.total_tax, result.max_rate, result.upper_max
        except Exception as exc:
            raise ValueError(f"Taxable income error: {exc}") from exc

        try:
            headroom_max = getUpperIncomeRate(headroom_rate, taxratedf)
        except Exception:
            headroom_max = 0

        if irmaa_limit is not None:
            if float(irmaa_limit) not in _irmaa_limits(year):
                raise ValueError(f"{irmaa_limit:,.0f} is not an IRMAA tier limit for {year}")
            if other_income + taxable_ss + tax_exempt_dividends + roth_taxable_in > irmaa_limit:
                warnings.append("Current income already exceeds the target IRMAA limit")
        elif maxrate > headroom_rate:
            warnings.append("Current tax rate exceeds target conversion rate")

        if atm_cap is not None and uppermax >= atm_cap:
            uppermax = atm_cap

        try:
            if irmaa_limit is not None and roth_amount <= 0:
                current_magi = other_income + taxable_ss + tax_exempt_dividends
                conversions = max(0.0, float(irmaa_limit) - current_magi)
                conversion_tax = (
                    calculate_taxable_income(taxable_ord + conversions, taxratedf).total_tax
                    - calculate_taxable_income(taxable_ord, taxratedf).total_tax
                )
            elif roth_amount > 0:
                conversions = roth_taxable_in
                conversion_tax = calc_roth_conversions_tax(maxrate, headroom_rate, uppermax, taxable_ord, headroom_max, conversions)
            else:
                conversions, conversion_tax = calc_roth_conversions(maxrate, headroom_rate, uppermax, taxable_ord, headroom_max, 0)
        except Exception as exc:
            warnings.append(f"Roth conversion error: {exc}")
            conversions, conversion_tax = 0, 0

        new_ss = _taxable_ss(conversions)
        if abs(new_ss - taxable_ss) < 0.01 and abs(conversions - conv_est) < 0.01:
            break
        taxable_ss = (taxable_ss + new_ss) / 2
        conv_est = (conv_est + conversions) / 2
    taxable_ss = _taxable_ss(conversions)
    gross_conv = roth_amount if roth_amount > 0 else conversions / (1 - basis_ratio)    # conversions is the taxable part
    basis_in_conv = gross_conv * basis_ratio
    basis_used = min(ira_basis, basis_ratio * (trad_dist + gross_conv)) if ira_basis > 0 else 0.0
    basis_left = ira_basis - basis_used

    # Real AGI: every income source before deductions, including the Roth conversion and long-term gains.
    # MAGI = AGI + tax-exempt dividends. Non-taxable Social Security is not added back. IRMAA uses MAGI.
    agi = other_income + conversions + taxable_ss
    magi = agi + tax_exempt_dividends

    # Final taxable income, with the deduction at the final AGI.
    d = _deductions(agi)
    calc_daf = d["daf_gift"]
    taxable_ord, pref_taxable = _taxable_split(ordinary_wo_ss + taxable_ss + conversions, preferential, d["deduction"])
    result = calculate_taxable_income(taxable_ord, taxratedf)
    taxable_income, maxrate, uppermax = result.total_tax, result.max_rate, result.upper_max
    itemizing = d["itemized"] > std_deduction

    if d["daf_gift"] > d["daf_cap"] + 0.5:
        warnings.append(f"DAF contribution of {d['daf_gift']:,.0f} exceeds the AGI limit of {d['daf_cap']:,.0f}; "
                        "the excess carries forward for up to 5 years.")
    if cash_contributions > d["cash_ded"] + 0.5:
        warnings.append(f"Cash contributions of {cash_contributions:,.0f} exceed the 60% AGI limit of {d['cash_ded']:,.0f}; "
                        "the excess carries forward for up to 5 years.")
    if d["itemized"] - d["salt"] > 0 and d["itemized"] < std_deduction:      # only when the user entered deductions
        warnings.append(f"Itemized deductions of {d['itemized']:,.0f} are below the standard deduction of "
                        f"{std_deduction:,.0f}, so the standard deduction is used.")
    if lt_loss_carryforward < 0:
        warnings.append(f"Capital loss of {ltcg:,.0f} exceeds the ${abs(int(_ANNUAL_LOSS_CAP)):,}/year IRS limit "
                        f"(§1211(b)); ${abs(lt_loss_carryforward):,.0f} carries forward to next year.")

    try:
        irmaa_fees = _irmaa_surcharge(magi, irmaadf, people)
    except Exception:
        irmaa_fees = 0

    cg_tax = 0
    try:
        if pref_taxable != 0:
            cg_tax = calculate_cap_gains(taxable_ord, cgdf, pref_taxable)
    except Exception:
        pass

    atm_tax = 0
    try:
        atm_tax, _ = calculate_atm(taxable_ord, preferential, atmdf)
        if taxable_income > atm_tax:
            atm_tax = 0
    except Exception:
        pass

    # Net investment income tax (IRC 1411): 3.8% of the lesser of net investment income and AGI over the threshold.
    # NII = interest, dividends (ordinary and qualified), and gains; not wages, IRA distributions, conversions, Social
    # Security or tax-exempt income. Its "MAGI" is AGI, so tax-exempt dividends are NOT added back here (unlike IRMAA).
    nii = max(0.0, interest_income + preferential + cg_income_st)

    def _niit(agi_value: float) -> float:
        from strategy import calculate_niit
        try:
            return calculate_niit(nii, max(0.0, agi_value), filing_status)[0]
        except ValueError:
            return 0.0

    niit = _niit(agi)
    conversion_tax += niit - _niit(agi - conversions)    # a conversion can push AGI over the threshold

    irmaa_headroom = 0
    try:
        irmaa_headroom = _irmaa_surcharge(uppermax, irmaadf, people)
    except Exception:
        pass

    # --- Output columns, with the page's show/hide rules -------------------
    ordinary: list[dict] = []
    if agi != 0:
        ordinary.append(_metric("AGI", agi))
        ordinary.append(_metric("MAGI", magi))
    if taxable_ord + conversions > 0:
        ordinary.append(_metric("Taxable Ordinary Income", taxable_ord))   # after the deduction
        ordinary.append(_metric("Itemized Deductions" if itemizing else "Standard Deduction", d["deduction"]))
    if interest > 0:
        ordinary.append(_metric("Interest", interest))
    if ordinary_dividends > 0:
        ordinary.append(_metric("Ordinary Dividends", ordinary_dividends))
    if cg_income_st > 0:
        ordinary.append(_metric("ST Cap Gains", cg_income_st))
    if ss_benefits > 0:
        ordinary.append(_metric("Social Security Benefits", ss_benefits, group="Social Security"))
        ordinary.append(_metric("Taxable Social Security", taxable_ss, group="Social Security"))
        ordinary.append(_metric("Non-Taxable Social Security", ss_benefits - taxable_ss, group="Social Security"))
    # Special income: taxed at preferential rates (or otherwise not ordinary income), stacked on top of ordinary income.
    if cg_income_lt != 0:
        ordinary.append(_metric("LT Cap Gains", cg_income_lt, group="Special Income"))
    if lt_loss_carryforward < 0:
        ordinary.append(_metric("LT Loss Carryforward", lt_loss_carryforward, group="Special Income"))
    if qualified_dividends > 0:
        ordinary.append(_metric("Qualified Dividends", qualified_dividends, group="Special Income"))
    if tax_exempt_dividends > 0:
        ordinary.append(_metric("Tax-Exempt Dividends", tax_exempt_dividends, group="Special Income"))

    q_fed = max(0.0, taxable_income + cg_tax + niit - pd_tax_amount) / 4      # a refund / overpayment means nothing is due
    q_st = max(0.0, state_tax_due) / 4
    total_taxes = taxable_income + cg_tax + niit + irmaa_fees + state_tax
    eff_rate = (total_taxes / agi * 100) if agi > 0 else 0.0

    taxes: list[dict] = [
        _metric("Effective Tax Rate", eff_rate, "percent1"),
        _metric("Marginal Bracket", maxrate * 100, "percent0"),
    ]
    try:
        bracket_row = taxratedf[(taxratedf["rate"] - maxrate).abs() < 1e-9]
        drop_by = taxable_ord - float(bracket_row["lower"].iloc[0])
        if drop_by > 0 and maxrate > 0:
            taxes.append(_metric("Reduce AGI to drop bracket", drop_by, "money0"))
    except Exception:
        pass
    if taxable_income > 0:
        taxes.append(_metric("Income Tax", taxable_income + cg_tax - pd_tax_amount))
        taxes.append(_metric("Quarterly Fed", q_fed))
    if state_tax > 0:
        taxes.append(_metric("State Tax", state_tax_due))
        taxes.append(_metric("Quarterly State", q_st))
    if calc_daf > 0:
        taxes.append(_metric("DAF", calc_daf))
    if cash_contributions > 0:
        taxes.append(_metric("Cash Contributions", cash_contributions))
    if cg_tax > 0:
        taxes.append(_metric("LT Cap Gains Tax", cg_tax))
    if niit > 0:
        taxes.append(_metric("Net Investment Income Tax", niit))
    if irmaa_fees > 0:
        taxes.append(_metric(f"IRMAA Surcharge in {year + IRMAA_LOOKBACK_YEARS}", irmaa_fees))
    if irmaa_headroom > 0 and conversions > 0:
        taxes.append(_metric(f"IRMAA w/ Conversion in {year + IRMAA_LOOKBACK_YEARS}", irmaa_headroom))
    if atm_tax > taxable_income:
        taxes.append(_metric("Additional ATM Taxes", atm_tax - taxable_income))

    if trad_dist + gross_conv > 0:
        trad = [_metric("New Trad Balance", trad_value - trad_dist - gross_conv, delta=-trad_dist - gross_conv)]
    else:
        trad = [_metric("Trad Balance", trad_value)]
    if ira_basis > 0:
        trad.append(_metric("IRA Basis Carried Forward", basis_left, delta=-basis_used))

    if conversions > 0:
        roth = [
            _metric("New Roth Balance", roth_value + gross_conv, delta=gross_conv),
            _metric("Conversion", gross_conv),
            _metric("Conversion Tax", conversion_tax),
        ]
    else:
        roth = [_metric("Roth Balance", roth_value)]

    new_cash = cash_value - state_tax_due - cg_tax - niit - taxable_income + pd_tax_amount - max(0.0, cash_contributions)
    new_brok = taxable_value - calc_daf + trad_dist
    cash: list[dict] = []
    if new_cash != cash_value:
        cash.append(_metric("New Cash", new_cash, delta=new_cash - cash_value))
    else:
        cash.append(_metric("Cash Balance", cash_value))
    if new_brok != taxable_value:
        cash.append(_metric("New Broker", new_brok, delta=new_brok - taxable_value))
    else:
        cash.append(_metric("Broker Balance", taxable_value))

    # --- Tax Summary: income -> AGI, deductions (Schedule A) -> taxable income, then the taxes ----------------------
    fed_total = taxable_income + cg_tax + niit
    fed_due = fed_total - pd_tax_amount
    taxable_total = taxable_ord + pref_taxable
    burden = fed_total + irmaa_fees + state_tax
    cash_daf = daf_type == "cash"
    FULL, PREF, PART = ("Fully taxable", "taxable"), ("Preferential rate", "partial"), ("Partially taxable", "partial")

    income = []
    ira_badge = PART if basis_ratio > 0 else FULL
    for label, amount, badge, note in (
        ("Wages & Salary", wages, FULL, None), ("Taxable Interest", interest, FULL, None),
        ("Ordinary Dividends", ordinary_dividends, FULL, None), ("Qualified Dividends", qualified_dividends, PREF, None),
        ("Traditional IRA / 401(k) Distributions", deferred_dist, ira_badge,
         f"(taxable part of ${trad_dist:,.0f})" if basis_ratio > 0 else None),
        ("Roth Conversion (Trad \u2192 Roth)", conversions, ira_badge,
         f"(${gross_conv:,.0f} gross \u2212 ${basis_in_conv:,.0f} basis)" if basis_ratio > 0 else None),
        ("Short-Term Capital Gains", cg_income_st, FULL, None), ("Long-Term Capital Gains", cg_income_lt, PREF, None),
    ):
        if amount != 0:
            income.append(_row(label, amount, badge=badge, note=note))
    if ss_benefits > 0:
        income.append(_row("Social Security Benefits (gross)", ss_benefits, badge=PART))
        income.append(_row("Taxable portion", taxable_ss, indent=True))
    income.append(_row("Adjusted Gross Income (AGI)", agi, emph="total"))
    if tax_exempt_dividends > 0:
        income.append(_row("Tax-exempt dividends (not in AGI)", tax_exempt_dividends, indent=True))
        income.append(_row("MAGI (for IRMAA)", magi, indent=True))

    basis_rows = []
    if ira_basis > 0:
        basis_rows = [
            _row("Traditional IRA basis (carried in)", ira_basis),
            _row("Traditional IRA balance before distributions & conversion", ira_denominator),
            _row("Tax-free share (basis / balance)", basis_ratio * 100, kind="percent1", indent=True),
            _row("Roth Conversion (gross)", gross_conv),
            _row("Basis in conversion (not taxed)", basis_in_conv, sign="\u2212", deduct=True, indent=True),
            _row("Taxable conversion", conversions, indent=True),
        ]
        if trad_dist > 0:
            basis_rows += [
                _row("IRA Distributions (gross)", trad_dist),
                _row("Basis in distributions (not taxed)", trad_dist * basis_ratio, sign="\u2212", deduct=True, indent=True),
                _row("Taxable distributions", deferred_dist, indent=True),
            ]
        basis_rows += [
            _row("Basis used this year", basis_used, sign="\u2212", deduct=True, bold=True),
            _row("Remaining basis (carries to next year)", basis_left, tone="info", bold=True),
        ]

    schedule_a_rows = []
    if d["daf_gift"] > 0:
        schedule_a_rows += [
            _row("DAF Contribution (gifted this year)", d["daf_gift"], badge=("Sch A line 11" if cash_daf else "Sch A line 12", "ded")),
            _row(f"{'60%' if cash_daf else '30%'} of AGI limit (IRC \u00a7170)", d["daf_cap"], indent=True),
            _row("Deductible this year", d["daf_ded"], sign="\u2212", deduct=True, bold=True, indent=True),
        ]
        if d["daf_gift"] > d["daf_ded"] + 0.5:
            schedule_a_rows.append(_row("Remaining carryforward (carries to next year)", d["daf_gift"] - d["daf_ded"],
                                        indent=True, tone="info"))
    if d["cash_ded"] > 0:
        schedule_a_rows.append(_row("Cash Gifts", d["cash_ded"], sign="\u2212", deduct=True, badge=("Sch A line 11", "ded")))
    if salt_total > 0:
        schedule_a_rows += [
            _row("State & Local Taxes (SALT)", d["salt"], sign="\u2212", deduct=True,
                 badge=(f"Sch A line 5, capped ${d['salt_cap']:,.0f}", "ded")),
            _row("State income tax", max(0.0, state_tax), indent=True),
        ]
        if property_tax > 0:
            schedule_a_rows.append(_row("Property tax", property_tax, indent=True))
        if salt_total > d["salt_cap"]:
            schedule_a_rows.append(_row("SALT cap applied \u2014 excess disallowed", salt_total - d["salt_cap"], sign="+",
                                        indent=True, tone="warn"))
    if other_itemized > 0:
        schedule_a_rows.append(_row("Other Itemized Deductions", other_itemized, sign="\u2212", deduct=True,
                                    badge=("Sch A line 16", "ded")))
    if schedule_a_rows:
        std_row = _row("Standard Deduction", std_deduction, note="(reference)")
        schedule_a_rows.append(_row("Total Itemized Deductions", d["itemized"], sign="\u2212", deduct=True, bold=True))
        if itemizing:
            schedule_a_rows.append(_row("\u2713 Itemizing saves over standard deduction", d["itemized"] - std_deduction,
                                        sign="+", tone="good"))
        else:
            schedule_a_rows.append(_row("\u26a0 Itemized < standard \u2014 standard deduction used",
                                        text=f"${std_deduction - d['itemized']:,.0f} below std", tone="warn"))
    else:
        std_row = _row("Standard Deduction", std_deduction, sign="\u2212", deduct=True, badge=("Std deduction", "ded"))
    taxable_row = _row("Taxable Income", taxable_total, emph="total")

    taxes_rows = [_row("Federal Income Tax", fed_total, emph="tax")]
    if cg_tax > 0 or niit > 0:
        taxes_rows.append(_row("Tax on ordinary income", taxable_income, indent=True))
    if cg_tax > 0:
        taxes_rows.append(_row("Capital gains tax", cg_tax, indent=True))
    if niit > 0:
        taxes_rows.append(_row("Net investment income tax", niit, indent=True))
    taxes_rows.append(_row("Effective rate (fed / AGI)", fed_total / agi * 100 if agi > 0 else None, kind="percent1",
                           indent=True, text=None if agi > 0 else "\u2014"))
    if pd_tax_amount != 0:
        taxes_rows.append(_row("Less: estimated payments", pd_tax_amount, sign="\u2212", deduct=True, indent=True))
    taxes_rows.append(_row("Balance due" if fed_due >= 0 else "Refund", abs(fed_due), bold=True, indent=True))
    taxes_rows.append(_row("Next quarterly payment (Form 1040-ES)", q_fed, indent=True))
    if irmaa_fees > 0:
        taxes_rows.append(_row("IRMAA Medicare Surcharge", irmaa_fees, badge=(f"{year + IRMAA_LOOKBACK_YEARS} premiums", "partial")))
    taxes_rows.append(_row("State Income Tax", state_tax, emph="tax", badge=(f"flat {STATE_TAX_RATE:.0%} estimate", "state")))
    if prepaid_state != 0:
        taxes_rows.append(_row("Less: estimated payments", prepaid_state, sign="\u2212", deduct=True, indent=True))
    taxes_rows.append(_row("Balance due" if state_tax_due >= 0 else "Overpayment", abs(state_tax_due), bold=True, indent=True))
    taxes_rows.append(_row("Next quarterly payment", q_st, indent=True))
    taxes_rows.append(_row("Total Tax Burden", burden, emph="total"))
    taxes_rows.append(_row("All-in rate (total burden / AGI)", eff_rate if agi > 0 else None, kind="percent1", indent=True,
                           text=None if agi > 0 else "\u2014"))

    sections = [{"title": "Income", "sub": False, "rows": income}]
    if basis_rows:
        sections.append({"title": "Form 8606 \u2014 Nondeductible IRA Basis (pro-rata rule)", "sub": False, "rows": basis_rows})
    if schedule_a_rows:
        sections.append({"title": "Deductions", "sub": False, "rows": [std_row]})
        sections.append({"title": "Schedule A \u2014 Itemized Deductions", "sub": True, "rows": schedule_a_rows + [taxable_row]})
    else:
        sections.append({"title": "Deductions", "sub": False, "rows": [std_row, taxable_row]})
    sections.append({"title": "Tax Summary", "sub": False, "rows": taxes_rows})
    planning = [m for m in taxes if m["label"] not in _FORM_COVERED_METRICS]

    return _clean({
        "warnings": warnings,
        "summary": {"year": year, "sections": sections, "planning": planning},
        "columns": [
            {"title": "Ordinary Income", "metrics": ordinary},
            {"title": "Taxes Owed", "metrics": taxes},
            {"title": "Traditional", "metrics": trad},
            {"title": "Roth", "metrics": roth},
            {"title": "Cash & Broker", "metrics": cash},
        ],
    })


# ---------------------------------------------------------------------------
# Multi-year, QBI
# ---------------------------------------------------------------------------

def multi_year(
    *, start_year: int, filing_status: str, income: float, cg_lt: float,
    conversion: float, qbi: float, loss_cf: float, window: int,
) -> dict[str, Any]:
    years = range(window)
    res = build_rolling_tax_window(
        start_year=start_year,
        income_by_year={start_year + i: float(income) for i in years},
        cg_lt_by_year={start_year + i: float(cg_lt) for i in years},
        conversion_by_year={start_year + i: float(conversion) for i in years},
        qbi_by_year={start_year + i: float(qbi) for i in years},
        loss_carryforward=float(loss_cf),
        filing_status=filing_status,
        window=window,
    )
    out = _clean(res)
    out["window"] = window
    out["recommended_conversions"] = [
        {"year": int(y), "amount": a} for y, a in res.recommended_conversions.items()
    ]
    out.pop("recommended_harvesting", None)
    return out


def qbi(
    *, qbi_income: float, total_taxable_income: float, filing_status: str,
    w2_wages: float, ubia: float, is_sstb: bool,
) -> dict[str, Any]:
    r = calculate_qbi_deduction_full(
        qbi_income=float(qbi_income), total_taxable_income=float(total_taxable_income),
        w2_wages=float(w2_wages), ubia_qualified_property=float(ubia),
        is_sstb=bool(is_sstb), filing_status=filing_status,
    )
    out = _clean(r)
    out["estimated_savings"] = float(r["deduction"]) * QBI_SAVINGS_RATE
    out["savings_rate"] = QBI_SAVINGS_RATE
    return out


# ---------------------------------------------------------------------------
# Backdoor / BETR / Mega backdoor
# ---------------------------------------------------------------------------

def backdoor(
    *, year: int, age: int, magi: float, trad_balance: float, basis: float, filing_status: str,
) -> dict[str, Any]:
    return _clean(calculate_backdoor_roth(
        year=int(year), age=int(age), magi=float(magi),
        traditional_ira_balance=float(trad_balance),
        after_tax_ira_basis=float(basis), filing_status=filing_status,
    ))


def betr(
    *, conversion_amount: float, trad_balance: float, basis: float,
    current_rate: float, future_rate: float, annual_return: float,
    years: int, pay_from_taxable: bool, taxable_balance: float,
) -> dict[str, Any]:
    """Rates and return are fractions (0.24), as in the Streamlit page after its /100."""
    r = calculate_betr(BETRInputs(
        current_marginal_rate=float(current_rate), expected_future_rate=float(future_rate),
        conversion_amount=float(conversion_amount), traditional_ira_balance=float(trad_balance),
        nontaxable_basis=float(basis), pay_from_taxable=bool(pay_from_taxable),
        taxable_account_balance=float(taxable_balance), years_to_withdrawal=int(years),
        annual_return=float(annual_return),
    ))
    out = _clean(r)
    out["future_rate"] = float(future_rate)
    out["years"] = int(years)
    return out


def mega_backdoor(
    *, year: int, age: int, employee_deferral: float, employer_match: float,
    plan_allows_after_tax: bool, plan_allows_in_plan_conversion: bool,
) -> dict[str, Any]:
    return _clean(calculate_mega_backdoor_roth(
        year=int(year), age=int(age),
        employee_elective_deferral=float(employee_deferral),
        employer_match=float(employer_match),
        plan_allows_after_tax=bool(plan_allows_after_tax),
        plan_allows_in_plan_conversion=bool(plan_allows_in_plan_conversion),
    ))


# ---------------------------------------------------------------------------
# NUA / QCD / SEPP / harvesting
# ---------------------------------------------------------------------------

def nua(
    *, cost_basis: float, current_value: float, ordinary_rate: float, ltcg_rate: float, years: int,
) -> dict[str, Any]:
    """The page has no share count: it derives roughly ``int(value / 100)`` shares from the market value."""
    value = float(current_value)
    shares = value / max(1.0, value / max(1, int(value / 100)))
    cost_per = float(cost_basis) / max(1.0, shares)
    price_per = value / max(1.0, shares)
    return _clean(calculate_nua_analysis(
        ticker="EMPLOYER", shares=shares,
        cost_basis_per_share=cost_per, current_price_per_share=price_per,
        ordinary_income_tax_rate=float(ordinary_rate), ltcg_tax_rate=float(ltcg_rate),
        future_tax_rate=float(ordinary_rate), years_to_sale=int(years),
    ))


def qcd(
    *, year: int, age: int, ira_balance: float, rmd: float, agi: float,
    charitable: float, marginal_rate: float, filing_status: str,
) -> dict[str, Any]:
    return _clean(calculate_qcd_optimization(
        year=int(year), age=int(age), rmd_amount=float(rmd), ira_balance=float(ira_balance),
        planned_charitable_giving=float(charitable), agi_before_rmd=float(agi),
        marginal_tax_rate=float(marginal_rate), filing_status=filing_status,
    ))


def sepp(*, balance: float, age: int, rate: float, method: str, marginal_rate: float) -> dict[str, Any]:
    """``rate`` is the SEPP interest rate as a fraction (0.05)."""
    if method not in SEPP_METHODS:
        raise ValueError(f"Unknown SEPP method {method!r}. Valid methods: {', '.join(SEPP_METHODS)}")
    return _clean(calculate_sepp(
        account_balance=float(balance), age=int(age), method=method,
        afr=float(rate), marginal_tax_rate=float(marginal_rate),
    ))


def harvest(
    *, start_year: int, window: int, filing_status: str, income: float, unrealized_losses: float,
) -> dict[str, Any]:
    """Uses the page's synthetic position: 1,000 shares whose total loss equals ``unrealized_losses``."""
    positions = [{
        "ticker": "PORTFOLIO", "shares": 1000.0,
        "cost_basis": float(unrealized_losses) / 1000.0 + float(income) / 1000.0,
        "current_price": float(income) / 1000.0,
        "holding_period_days": 400,
    }] if float(unrealized_losses) > 0 else []
    plan = build_multi_year_loss_harvesting_plan(
        start_year=int(start_year),
        portfolio_positions=positions,
        income_by_year={int(start_year) + i: float(income) for i in range(window)},
        filing_status=filing_status,
        window=window,
    )
    rows = [
        {
            "year": int(y),
            "harvested": float(plan.harvest_amounts.get(y, 0)),
            "tax_savings": float(plan.tax_savings_by_year.get(y, 0)),
            "carryforward": float(plan.carryforward_by_year.get(y, 0)),
        }
        for y in plan.years
    ]
    return _clean({
        "window": window,
        "total_tax_savings": plan.total_tax_savings,
        "years_planned": len(plan.years),
        "positions": len(positions),
        "rows": rows,
        "notes": plan.notes,
    })
