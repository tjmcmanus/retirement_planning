"""Strategy service for the API.

Exposes withdrawal strategy data, plus the six views that were previously
only available in the Streamlit version of pages/5_strategy.py:
  - Key Events Timeline
  - Money Flow (per-year Sankey data)
  - Month-by-Month Plan
  - Bucket Strategy Analysis
  - Tax Analytics
  - Income & Expense breakdown
"""
from __future__ import annotations

import calendar
import datetime as dt
import math
from typing import Any

import numpy as np
import pandas as pd

import app_cache
from config import get_config_manager, reload_config
from salt_cap import salt_cap_for
from strategy import build_withdrawal_strategy_display

END_YEAR_DEFAULT = 2050


# ---------------------------------------------------------------------------
# Serialisation helpers
# ---------------------------------------------------------------------------

def _jsonable(v: Any) -> Any:
    if v is None:
        return None
    if isinstance(v, (np.integer,)):
        return int(v)
    if isinstance(v, (float, np.floating)):
        f = float(v)
        return None if math.isnan(f) or math.isinf(f) else f
    if isinstance(v, (pd.Timestamp, dt.datetime, dt.date)):
        return v.isoformat()
    if isinstance(v, np.bool_):
        return bool(v)
    if v is pd.NaT:
        return None
    return v


def df_to_records(df: pd.DataFrame) -> list[dict[str, Any]]:
    return [{str(k): _jsonable(v) for k, v in row.items()} for row in df.to_dict("records")]


# ---------------------------------------------------------------------------
# Internal: build strategy DataFrame (cached per process run)
# ---------------------------------------------------------------------------

_CACHE_TTL = 300.0

# Bump this when new DataFrame columns are added so in-process caches are
# automatically invalidated without requiring a server restart.
_SCHEMA_VERSION = 5  # fix state tax zero bug in RMD-lookback recalculation path


def clear_strategy_cache() -> None:
    _build_strategy.clear()


# Cached through app_cache so that app_cache.clear_all() (called after every config,
# tax-table and portfolio save) also drops it. A private cache here was never cleared,
# so changing a tax strategy kept returning the previous plan for up to 5 minutes.
@app_cache.cache_data(ttl=_CACHE_TTL)
def _build_strategy(start_year: int | None, end_year: int, _schema: int = _SCHEMA_VERSION) -> tuple[pd.DataFrame, pd.DataFrame, dict]:
    """Return (strategy_df, balances_df, cfg_snapshot); results are memoised by app_cache."""
    reload_config()
    cfg = get_config_manager()
    effective_start = start_year or dt.date.today().year
    rate = float(cfg.get("financial_assumptions", "expected_rate_of_return", 6) or 6) / 100
    _filing_status = str(cfg.get("tax_info", "filing_status", "married_filing_jointly") or "married_filing_jointly")
    _state = str(cfg.get("personal_info", "retirement_state", "FL") or "FL").upper()
    # Build per-year strategy overrides from saved annual_conversion_overrides config.
    # Schema: {"2029": {"max_conversion_rate": 0.24}, "2030": {"max_conversion_rate": 0.24}, ...}
    _raw_overrides = cfg.get("tax_strategy", "annual_conversion_overrides", None) or {}
    _per_year_overrides: dict[int, dict] | None = None
    if isinstance(_raw_overrides, dict) and _raw_overrides:
        _per_year_overrides = {
            int(yr): {"max_conversion_rate": float(ov["max_conversion_rate"])}
            for yr, ov in _raw_overrides.items()
            if isinstance(ov, dict) and "max_conversion_rate" in ov
        } or None

    strategy_df, balances_df = build_withdrawal_strategy_display(
        start_year=effective_start,
        end_year=end_year,
        growth_rate=1 + rate,
        expense_inflation_rate=float(
            cfg.get("financial_assumptions", "expense_inflation_rate", 3.0) or 3.0
        ) / 100,
        person1_name=cfg.get("personal_info", "person1_name", "Person1"),
        person2_name=cfg.get("personal_info", "person2_name", "Person2"),
        max_conversion_rate=float(
            cfg.get("tax_strategy", "max_roth_conversion_tax_rate", 24) or 24
        ) / 100,
        aca_optimize=bool(cfg.get("healthcare", "aca_marketplace_enrolled", False)),
        ss_claiming_age=int(cfg.get("social_security", "person1_ssi_age", 70) or 70),
        filing_status=_filing_status,
        state=_state,
        per_year_strategy_overrides=_per_year_overrides,
    )
    cfg_snap = {
        "start_year": effective_start,
        "end_year": end_year,
        "rate": rate,
        "person1_name": cfg.get("personal_info", "person1_name", "Person1"),
        "person2_name": cfg.get("personal_info", "person2_name", "Person2"),
        "person1_ss_age": int(cfg.get("social_security", "person1_ssi_age", 70) or 70),
        "person2_ss_age": int(cfg.get("social_security", "person2_ssi_age", 70) or 70),
        "person1_retirement_age": int(cfg.get("personal_info", "person1_retirement_age", 67) or 67),
        "person2_retirement_age": int(cfg.get("personal_info", "person2_retirement_age", 62) or 62),
        "annual_expenses": float(cfg.get("financial_assumptions", "expected_annual_expenses", 120_000) or 120_000),
    }
    return strategy_df, balances_df, cfg_snap


# ---------------------------------------------------------------------------
# Public: main strategy endpoint (existing)
# ---------------------------------------------------------------------------

DECISION_LOG_COL = "Decision Log"


def _plain(v: Any) -> Any:
    """Make a decision's supporting values JSON-safe (numpy, dates, nested containers, odd objects)."""
    if isinstance(v, dict):
        return {str(k): _plain(x) for k, x in v.items()}
    if isinstance(v, (list, tuple, set)):
        return [_plain(x) for x in v]
    if isinstance(v, (str, bool)) or v is None:
        return v
    if isinstance(v, (int, float, np.number, np.bool_, pd.Timestamp, dt.datetime, dt.date)):
        return _jsonable(v)
    return str(v)


def withdrawal_strategy(
    start_year: int | None = None,
    end_year: int = END_YEAR_DEFAULT,
) -> dict[str, Any]:
    strategy_df, balances_df, cfg = _build_strategy(start_year, end_year)
    # The decision log holds objects, not table data; it is served by decision_log() instead.
    strategy_df = strategy_df.drop(columns=[DECISION_LOG_COL], errors="ignore")
    return {
        "start_year": cfg["start_year"],
        "end_year": end_year,
        "assumptions": {"expected_rate_of_return": cfg["rate"]},
        "columns": [str(c) for c in strategy_df.columns],
        "strategy": df_to_records(strategy_df),
        "balances": df_to_records(balances_df),
    }


def decision_log(
    year: int,
    start_year: int | None = None,
    end_year: int = END_YEAR_DEFAULT,
) -> dict[str, Any]:
    """The reasons the engine recorded for one year, grouped by category."""
    strategy_df, _, _ = _build_strategy(start_year, end_year)
    rows = strategy_df[strategy_df["Year"] == year]
    if rows.empty:
        raise ValueError(f"Year {year} is outside the strategy range")
    row = rows.iloc[0]
    log = row.get(DECISION_LOG_COL) if DECISION_LOG_COL in strategy_df.columns else None

    groups: list[dict[str, Any]] = []
    if log is not None and hasattr(log, "__dataclass_fields__"):
        for name in log.__dataclass_fields__:
            entries = [
                {"decision": d.decision, "action": d.action, "reason": d.reason, "values": _plain(d.values)}
                for d in getattr(log, name)
            ]
            if entries:
                groups.append({"category": name, "decisions": entries})

    def amount(col: str) -> float:
        return _val(row, col)

    # Fetch standard deduction for the selected year
    cfg = get_config_manager()
    filing_status = cfg.get("tax_info", "filing_status", "married_filing_jointly")
    std_deduction = 30_000.0  # 2026 MFJ fallback
    try:
        from load_data import get_std_deduction
        _sd = get_std_deduction(year, filing_status)
        if not _sd.empty:
            std_deduction = float(_sd["deduction"].iloc[0])
    except Exception:
        pass

    # Property tax for SALT calculation (State + Property Tax, capped by the year's MAGI-phased-out SALT cap)
    property_tax = 0.0
    try:
        property_tax = float(
            cfg.get("expenses", "living_expenses", {}).get("property_tax", 0) or 0
        )
    except (TypeError, AttributeError, ValueError):
        pass

    state_tax_val = amount("State Tax")
    salt_cap = salt_cap_for(amount("MAGI"), year, filing_status)
    salt = min(salt_cap, state_tax_val + property_tax)

    # DAF fields — new contribution, prior carryforward, engine-computed deductible
    agi_val = amount("AGI")
    daf_contribution_val = amount("DAF Contribution")
    daf_cf_prior = amount("DAF CF Prior")   # carryforward entering this year
    daf_cf_new   = amount("DAF CF New")     # carryforward leaving this year
    daf_deductible_val = amount("DAF Deductible")  # engine-computed, 30%-capped

    # Fallback for cached runs before these columns existed.
    # Also detect carryforward-only years where daf_deductible > daf_contribution.
    has_daf_activity = (
        daf_contribution_val > 0.0
        or daf_cf_prior > 0.0
        or daf_deductible_val > daf_contribution_val  # carryforward being consumed
    )
    if daf_cf_prior == 0.0 and daf_deductible_val > daf_contribution_val:
        # Reconstruct carryforward prior from deductible excess (old cache fallback)
        daf_cf_prior = daf_deductible_val - daf_contribution_val
    if daf_deductible_val == 0.0 and has_daf_activity:
        daf_deductible_val = min(daf_contribution_val + daf_cf_prior, agi_val * 0.30)
        daf_cf_new = max(0.0, (daf_contribution_val + daf_cf_prior) - daf_deductible_val)

    daf_30pct_limit = agi_val * 0.30
    # Amount consumed from prior carryforward this year
    daf_cf_consumed = max(0.0, daf_deductible_val - daf_contribution_val)
    # Remaining carryforward after this year
    daf_carryforward_out = daf_cf_new  # already computed by engine

    total_itemized = daf_deductible_val + salt
    using_itemized = total_itemized > std_deduction

    # ── IRMAA lookback warning ──────────────────────────────────────────────
    # IRMAA is based on MAGI from 2 years prior (the "lookback").  For pre-Medicare
    # years where someone turns 65 within 1–2 years, warn if this year's MAGI will
    # trigger an IRMAA surcharge when Medicare begins.
    magi_val = amount("MAGI")
    irmaa_lookback: dict | None = None
    try:
        age_str = str(row.get("Age", ""))
        age1 = age2 = 0
        if "/" in age_str:
            parts = age_str.split("/")
            age1 = int(parts[0].strip())
            age2 = int(parts[1].strip()) if len(parts) > 1 else 0
        elif age_str.strip().isdigit():
            age1 = int(age_str.strip())

        # Determine how many people will be on Medicare within the 2-year lookback
        # window, and find the earliest Medicare-start year that uses this year's MAGI.
        people_affected: list[dict] = []
        for age, label in [(age1, "Person 1"), (age2, "Person 2")]:
            if age <= 0:
                continue
            # They are already on Medicare (65+) — IRMAA is current-year, not lookback
            if age >= 65:
                continue
            # Medicare starts at 65; they will start in (65 - age) years.
            # IRMAA uses a 2-year lookback, so this year's MAGI affects premiums
            # starting 2 years later.  Warn if they hit Medicare in years 1 or 2.
            years_to_medicare = 65 - age
            if 1 <= years_to_medicare <= 2:
                medicare_year = year + years_to_medicare
                people_affected.append({"label": label, "medicare_year": medicare_year})

        if people_affected:
            # Use the earliest Medicare-start year for the threshold lookup
            medicare_year = min(p["medicare_year"] for p in people_affected)

            from load_data import get_medicare_costs
            irmaa_df = get_medicare_costs(medicare_year)
            if irmaa_df.empty:
                # Fall back to most recent available year
                irmaa_df = get_medicare_costs(2026)

            # Find which IRMAA tier this year's MAGI falls into.
            # Tier numbers count only the surcharge tiers (lower > 0): Tier 1, 2 … 5.
            irmaa_tier: dict | None = None
            tier_number = 0
            current_tier_number = 0
            for _, tier_row in irmaa_df.sort_values("lower").iterrows():
                lower = float(tier_row["lower"])
                upper = float(tier_row["upper"])
                if lower > 0:
                    current_tier_number += 1
                if magi_val > lower:
                    irmaa_tier = {
                        "lower": lower,
                        "upper": upper,
                        "part_b_monthly": float(tier_row.get("part_b_monthly", 0)),
                        "part_d_irmaa_monthly": float(tier_row.get("part_d_irmaa_monthly", 0)),
                    }
                    tier_number = current_tier_number
                # stop at the tier that contains the MAGI (tiers are sorted ascending)
                if magi_val <= upper:
                    break

            if irmaa_tier and irmaa_tier["lower"] > 0:
                # Both Part B and Part D IRMAA apply per person on Medicare
                monthly_surcharge_per_person = (
                    irmaa_tier["part_b_monthly"] - irmaa_df[irmaa_df["lower"] == 0]["part_b_monthly"].iloc[0]
                    + irmaa_tier["part_d_irmaa_monthly"]
                )
                annual_surcharge = monthly_surcharge_per_person * 12 * len(people_affected)
                irmaa_lookback = {
                    "medicare_year": medicare_year,
                    "magi_tested": magi_val,
                    "tier_number": tier_number,
                    "tier_lower": irmaa_tier["lower"],
                    "tier_upper": irmaa_tier["upper"] if irmaa_tier["upper"] < 4_000_000 else None,
                    "annual_surcharge": round(annual_surcharge),
                    "people": [p["label"] for p in people_affected],
                    "threshold_to_avoid": irmaa_tier["lower"],
                }
    except Exception:
        pass  # lookback warning is advisory only — never crash the main response

    _state_code = str(cfg.get("personal_info", "retirement_state", "FL") or "FL").upper()
    _NO_TAX_STATES = {'FL', 'TX', 'WA', 'NV', 'SD', 'WY', 'AK', 'TN', 'NH'}
    _RETIREMENT_EXEMPT_STATES = {'PA', 'IL', 'MS'}  # tax LTCG but exempt retirement income/SS

    return {
        "year": int(year),
        "stage": str(row.get("Stage", "")),
        "state": _state_code,
        "is_no_tax_state": _state_code in _NO_TAX_STATES,
        "is_retirement_exempt_state": _state_code in _RETIREMENT_EXEMPT_STATES,
        "summary": {
            "trad_to_cash": amount("Trad→\nCash"),
            "trad_to_brok": amount("Trad→\nBrok"),
            "trad_to_roth": amount("Trad→\nRoth"),
            "brok_to_cash": amount("Brok→\nCash"),
            "daf_contribution": daf_contribution_val,
            "daf_cf_prior": daf_cf_prior,
            "daf_deductible": daf_deductible_val,
            "daf_30pct_limit": daf_30pct_limit,
            "daf_cf_consumed": daf_cf_consumed,
            "daf_carryforward_out": daf_carryforward_out,
            "has_daf_activity": has_daf_activity,
            "agi": agi_val,
            "magi": magi_val,
            "federal_tax": amount("Federal Tax"),
            "state_tax": state_tax_val,
            "irmaa": amount("IRMAA Penalty"),
            "wages": amount("Wages"),
            "ss_benefits": amount("SS Benefits"),
            "rmd": amount("RMD"),
            "roth_cash": amount("Roth→\nCash"),
            "ltcg_harvested": amount("LTCG Harvested"),
            "std_deduction": std_deduction,
            "property_tax": property_tax,
            "salt": salt,
            "salt_cap": salt_cap,
            "total_itemized": total_itemized,
            "using_itemized": using_itemized,
            "irmaa_lookback": irmaa_lookback,
        },
        "groups": groups,
    }


# ---------------------------------------------------------------------------
# Key Events Timeline
# ---------------------------------------------------------------------------

def _val(row: "pd.Series", col: str) -> float:
    v = row.get(col, 0)
    try:
        return float(v) if v is not None and v == v else 0.0
    except (TypeError, ValueError):
        return 0.0


def timeline_events(
    start_year: int | None = None,
    end_year: int = END_YEAR_DEFAULT,
) -> dict[str, Any]:
    strategy_df, _, cfg = _build_strategy(start_year, end_year)

    p1_name = cfg["person1_name"]
    p2_name = cfg["person2_name"]
    p1_ss_age = cfg["person1_ss_age"]
    p2_ss_age = cfg["person2_ss_age"]
    p1_ret_age = cfg["person1_retirement_age"]
    p2_ret_age = cfg["person2_retirement_age"]

    events: list[dict] = []
    start = int(strategy_df.iloc[0]["Year"])
    limit = start + 15
    p1_ss_done = p2_ss_done = p1_med_done = p2_med_done = False

    for _, row in strategy_df.iterrows():
        year = int(row["Year"])
        if year > limit:
            break
        age_str = str(row.get("Age", ""))
        age1 = age2 = 0
        if "/" in age_str:
            parts = age_str.split("/")
            try:
                age1 = int(parts[0].strip())
                age2 = int(parts[1].strip()) if len(parts) > 1 else 0
            except (ValueError, IndexError):
                pass

        # Social Security
        ss = _val(row, "SS Benefits")
        if ss > 0:
            if age1 >= p1_ss_age and not p1_ss_done:
                events.append({"year": year, "event": f"{p1_name} SS Begins",
                                "details": f"Age {age1}", "category": "ss"})
                p1_ss_done = True
            if age2 >= p2_ss_age and age2 > 0 and not p2_ss_done:
                events.append({"year": year, "event": f"{p2_name} SS Begins",
                                "details": f"Age {age2}", "category": "ss"})
                p2_ss_done = True

        # Medicare
        if age1 == 65 and not p1_med_done:
            events.append({"year": year, "event": f"{p1_name} Medicare",
                           "details": "Age 65", "category": "medicare"})
            p1_med_done = True
        if age2 == 65 and age2 > 0 and not p2_med_done:
            events.append({"year": year, "event": f"{p2_name} Medicare",
                           "details": "Age 65", "category": "medicare"})
            p2_med_done = True

        # RMDs first year
        rmd = _val(row, "RMD")
        prev_rmd = 0.0
        idx = list(strategy_df.index).index(row.name) if row.name in strategy_df.index else -1
        if idx > 0:
            prev_rmd = _val(strategy_df.iloc[idx - 1], "RMD")
        if rmd > 0 and prev_rmd == 0:
            events.append({"year": year, "event": "RMDs Begin",
                           "details": f"${rmd:,.0f} required", "category": "rmd"})

        # Large Roth conversions
        conv = _val(row, "Trad→\nRoth")
        if conv > 50_000:
            events.append({"year": year, "event": "Major Roth Conversion",
                           "details": f"${conv:,.0f}", "category": "roth"})

    return {"events": events}


# ---------------------------------------------------------------------------
# Money Flow (Sankey data for a single year)
# ---------------------------------------------------------------------------

def money_flow(
    year: int,
    start_year: int | None = None,
    end_year: int = END_YEAR_DEFAULT,
) -> dict[str, Any]:
    strategy_df, _, _ = _build_strategy(start_year, end_year)

    rows = strategy_df[strategy_df["Year"] == year]
    if rows.empty:
        return {"sources": [], "targets": [], "values": [], "labels": []}

    row = rows.iloc[0]

    def v(col: str) -> float:
        return _val(row, col)

    sources, targets, values = [], [], []

    wages = v("Wages")
    payroll = v("Wages→\nPayroll")
    if wages > 1000:
        if payroll > 1000:
            sources.append("Wages/Salary"); targets.append("Payroll Taxes"); values.append(payroll)
        after = wages - payroll
        sources.append("Wages/Salary"); targets.append("Cash/Spending"); values.append(after)

    trad_cash = v("Trad→\nCash")
    if trad_cash > 1000:
        sources.append("Traditional IRA/401(k)"); targets.append("Cash/Spending"); values.append(trad_cash)

    brok_cash = v("Brok→\nCash")
    if brok_cash > 1000:
        sources.append("Brokerage"); targets.append("Cash/Spending"); values.append(brok_cash)

    roth_cash = v("Roth→\nCash")
    if roth_cash > 1000:
        sources.append("Roth IRA/401(k)"); targets.append("Cash/Spending"); values.append(roth_cash)

    ss = v("SS Benefits")
    if ss > 1000:
        sources.append("Social Security"); targets.append("Cash/Spending"); values.append(ss)

    expenses = v("Expenses")
    if expenses > 1000:
        sources.append("Cash/Spending"); targets.append("Living Expenses"); values.append(expenses)

    hc = v("Healthcare Cost")
    if hc > 1000:
        sources.append("Cash/Spending"); targets.append("Healthcare"); values.append(hc)

    fed = v("Federal Tax")
    if fed > 1000:
        sources.append("Cash/Spending"); targets.append("Federal Tax"); values.append(fed)

    state = v("State Tax")
    if state > 1000:
        sources.append("Cash/Spending"); targets.append("State Tax"); values.append(state)

    trad_roth = v("Trad→\nRoth")
    if trad_roth > 1000:
        sources.append("Traditional IRA/401(k)"); targets.append("Roth Conversion"); values.append(trad_roth)

    trad_brok = v("Trad→\nBrok")
    if trad_brok > 1000:
        sources.append("Traditional IRA/401(k)"); targets.append("Brokerage"); values.append(trad_brok)

    daf = v("DAF Contribution")
    if daf > 1000:
        sources.append("Brokerage"); targets.append("DAF (Charitable)"); values.append(daf)

    labels = list(dict.fromkeys(sources + targets))
    src_idx = [labels.index(s) for s in sources]
    tgt_idx = [labels.index(t) for t in targets]

    return {
        "year": year,
        "labels": labels,
        "sources": src_idx,
        "targets": tgt_idx,
        "values": values,
        "available_years": [int(y) for y in strategy_df["Year"].tolist()],
    }


# ---------------------------------------------------------------------------
# Month-by-Month Plan
# ---------------------------------------------------------------------------

_MONTH_NAMES = list(calendar.month_name)[1:]

def monthly_plan(
    year: int,
    start_year: int | None = None,
    end_year: int = END_YEAR_DEFAULT,
) -> dict[str, Any]:
    from config import get_config_manager as _gcfg
    strategy_df, _, cfg = _build_strategy(start_year, end_year)

    rows = strategy_df[strategy_df["Year"] == year]
    if rows.empty:
        return {"year": year, "months": [], "available_years": []}

    row = rows.iloc[0]
    p1 = cfg["person1_name"]
    p2 = cfg["person2_name"]

    def v(col: str) -> float:
        return _val(row, col)

    # Read January Bracket-Fill setting from config
    _cfg_mgr = _gcfg()
    jan_bracket_enabled = bool(_cfg_mgr.get("tax_strategy", "use_january_bracket_fill_strategy", False))

    trad_roth = v("Trad→\nRoth")
    trad_cash = v("Trad→\nCash")
    trad_brok = v("Trad→\nBrok")
    rmd_total = v("RMD")
    rmd_p1 = v("RMD Person1") or rmd_total * 0.70
    rmd_p2 = v("RMD Person2") or rmd_total * 0.30

    months = []
    for m in range(1, 13):
        actions = []

        # Q estimated taxes (Apr=Q1, Jun=Q2, Sep=Q3, Jan=Q4-prior)
        fed = v("Federal Tax")
        if fed > 0 and m in (1, 4, 6, 9):
            q_fed = fed / 4
            q_state = v("State Tax") / 4
            q_total = q_fed + q_state
            label = {1: "Q4 Prior Year", 4: "Q1", 6: "Q2", 9: "Q3"}[m]
            if q_state > 0:
                actions.append({"label": f"{label} Estimated Tax", "amount": q_total,
                                 "detail": f"Fed ${q_fed:,.0f} + State ${q_state:,.0f}"})
            else:
                actions.append({"label": f"{label} Estimated Tax (Federal)", "amount": q_fed, "detail": ""})

        if jan_bracket_enabled:
            # ── JANUARY BRACKET-FILL MODE ────────────────────────────────────
            # January: single lump Traditional withdrawal + Roth conversion.
            # Quarterly Roth and Trad→Cash are suppressed.
            if m == 1:
                if trad_cash > 0:
                    actions.append({"label": f"January Withdrawal — {p1}",
                                    "amount": trad_cash * 0.70,
                                    "detail": "IBM 401k → PNC, full-year funding"})
                    if trad_cash * 0.30 >= 500:
                        actions.append({"label": f"January Withdrawal — {p2}",
                                        "amount": trad_cash * 0.30,
                                        "detail": "Highmark 401k → PNC"})
                if trad_roth > 0:
                    actions.append({"label": f"Roth Conversion — {p1}",
                                    "amount": trad_roth * 0.70,
                                    "detail": "IBM 401k→Schwab Roth, bracket-fill"})
                    actions.append({"label": f"Roth Conversion — {p2}",
                                    "amount": trad_roth * 0.30,
                                    "detail": "Highmark 401k→Schwab Roth, bracket-fill"})

            # March: 60-day rollover redeposit reminder
            if m == 3 and trad_roth > 0:
                actions.append({"label": "60-Day Rollover Redeposit Deadline",
                                 "amount": 0,
                                 "detail": "~60 days after January conversion — redeposit withheld funds"})

            # June: mid-year PNC Savings health check
            if m == 6:
                actions.append({"label": "Mid-Year PNC Savings Check",
                                 "amount": 0,
                                 "detail": "Verify balance above safety reserve; supplement from Brokerage if needed"})

        else:
            # ── STANDARD QUARTERLY MODE ──────────────────────────────────────
            # Roth conversions quarterly (Jan, Apr, Jul, Oct)
            if trad_roth > 0 and m in (1, 4, 7, 10):
                q = trad_roth / 4
                actions.append({"label": f"Roth Conversion — {p1}", "amount": q * 0.70,
                                 "detail": "IBM 401k→Schwab Roth"})
                actions.append({"label": f"Roth Conversion — {p2}", "amount": q * 0.30,
                                 "detail": "Highmark 401k→Schwab Roth"})

            # Trad→Cash monthly
            if trad_cash > 0:
                mc = trad_cash / 12
                if mc >= 500:
                    actions.append({"label": f"Trad→Cash — {p1}", "amount": mc,
                                     "detail": "IBM 401k → PNC for expenses"})

        # RMDs quarterly — always shown regardless of mode
        if rmd_total > 0 and m in (3, 6, 9, 12):
            actions.append({"label": f"RMD — {p1}", "amount": rmd_p1 / 4,
                             "detail": "IBM 401k → Brokerage, mandatory"})
            actions.append({"label": f"RMD — {p2}", "amount": rmd_p2 / 4,
                             "detail": "Highmark 401k → Brokerage, mandatory"})

        # Trad→Brokerage replenishment.
        # January Bracket-Fill mode: full-year transfer in January only.
        # Standard mode: quarterly (Jan, Apr, Jul, Oct).
        if trad_brok > 0:
            if jan_bracket_enabled:
                if m == 1:
                    actions.append({"label": f"Trad→Brokerage — {p1}",
                                    "amount": trad_brok * 0.70,
                                    "detail": "IBM 401k → Schwab-8457, full-year"})
                    p2b = trad_brok * 0.30
                    if p2b >= 500:
                        actions.append({"label": f"Trad→Brokerage — {p2}",
                                        "amount": p2b,
                                        "detail": "Highmark 401k → Schwab-8457, full-year"})
            else:
                if m in (1, 4, 7, 10):
                    q = trad_brok / 4
                    actions.append({"label": f"Trad→Brokerage — {p1}", "amount": q * 0.70, "detail": ""})
                    p2b = q * 0.30
                    if p2b >= 500:
                        actions.append({"label": f"Trad→Brokerage — {p2}", "amount": p2b, "detail": ""})

        # Rebalance review quarterly
        if m in (3, 6, 9, 12):
            actions.append({"label": "Portfolio Rebalance Review", "amount": 0, "detail": ""})

        # Strategy review
        if m in (1, 7):
            actions.append({"label": "Strategy Review & Adjustment", "amount": 0, "detail": ""})

        # Healthcare premiums summary
        if m == 1:
            hc = v("Healthcare Cost")
            if hc > 0:
                actions.append({"label": "Healthcare Premiums", "amount": hc / 12,
                                 "detail": "monthly cost"})

        # DAF year-end
        if m == 12:
            daf = v("DAF Contribution")
            if daf > 0:
                actions.append({"label": "DAF Contribution", "amount": daf,
                                 "detail": "Year-end charitable giving"})

        months.append({"month": _MONTH_NAMES[m - 1], "month_num": m, "actions": actions})

    return {
        "year": year,
        "months": months,
        "jan_bracket_enabled": jan_bracket_enabled,
        "available_years": [int(y) for y in strategy_df["Year"].tolist()],
    }


# ---------------------------------------------------------------------------
# Bucket Strategy
# ---------------------------------------------------------------------------

def bucket_analysis() -> dict[str, Any]:
    try:
        from bucket_strategy import analyze_portfolio_buckets, load_bucket_config, BucketType
        cfg_b = load_bucket_config()
        if not cfg_b.enabled:
            return {"enabled": False}
        summary = analyze_portfolio_buckets()
        holdings = [
            {
                "symbol": h.symbol,
                "name": h.name,
                "value": _jsonable(h.current_value),
                "bucket": h.bucket_assignment.value,
                "asset_class": h.asset_class.value,
            }
            for h in summary.holdings
        ]
        return {
            "enabled": True,
            "bucket1": {"value": _jsonable(summary.bucket_1_value),
                        "target": _jsonable(summary.bucket_1_target),
                        "pct": _jsonable(summary.bucket_1_pct),
                        "drift": _jsonable(summary.get_bucket_drift(BucketType.BUCKET_1_SAFETY))},
            "bucket2": {"value": _jsonable(summary.bucket_2_value),
                        "target": _jsonable(summary.bucket_2_target),
                        "pct": _jsonable(summary.bucket_2_pct),
                        "drift": _jsonable(summary.get_bucket_drift(BucketType.BUCKET_2_TRANSITION))},
            "bucket3": {"value": _jsonable(summary.bucket_3_value),
                        "target": _jsonable(summary.bucket_3_target),
                        "pct": _jsonable(summary.bucket_3_pct),
                        "drift": _jsonable(summary.get_bucket_drift(BucketType.BUCKET_3_GROWTH))},
            "total": _jsonable(summary.total_portfolio_value),
            "needs_rebalancing": bool(summary.needs_rebalancing),
            "holdings": holdings,
        }
    except Exception as exc:
        return {"enabled": False, "error": str(exc)}


# ---------------------------------------------------------------------------
# Tax Analytics
# ---------------------------------------------------------------------------

def tax_analytics(
    start_year: int | None = None,
    end_year: int = END_YEAR_DEFAULT,
) -> dict[str, Any]:
    strategy_df, balances_df, cfg = _build_strategy(start_year, end_year)

    def col(name: str) -> "pd.Series":
        return strategy_df[name] if name in strategy_df.columns else pd.Series(0.0, index=strategy_df.index)

    def bcol(name: str) -> "pd.Series":
        return balances_df[name] if name in balances_df.columns else pd.Series(0.0, index=balances_df.index)

    # Note: "Federal Tax" in strategy_df = federal_ordinary + ltcg + state (full total per stage logic).
    # "State Tax" is stored separately but already baked into "Federal Tax".
    fed = col("Federal Tax").sum()    # federal_ordinary + ltcg + state
    state = col("State Tax").sum()
    irmaa = col("IRMAA Penalty").sum()
    payroll = col("Wages→\nPayroll").sum()
    ltcg_total = col("LTCG Tax").sum()
    # True total = fed (which already includes state) + irmaa + payroll
    total_taxes = fed + irmaa + payroll

    # Per-year breakdown for charts
    years_data = []
    for _, row in strategy_df.iterrows():
        agi = _val(row, "AGI")
        fed   = _val(row, "Federal Tax")   # = federal_ordinary + ltcg + state (full total)
        state = _val(row, "State Tax")
        ltcg  = _val(row, "LTCG Tax")
        irm   = _val(row, "IRMAA Penalty")
        fica  = _val(row, "Wages→\nPayroll")
        federal_ordinary = fed - ltcg - state  # isolate federal ordinary only
        years_data.append({
            "year":               int(row["Year"]),
            "federal_income_tax": max(0.0, federal_ordinary),
            "federal_ltcg_tax":   ltcg,
            "federal_tax":        fed,           # kept for rate calculations
            "state_tax":          state,
            "irmaa":              irm,
            "payroll":            fica,
            "agi":                agi,
            "roth_conversion":    _val(row, "Trad→\nRoth"),
            # Three rate lines (all / AGI).
            # Note: fed = federal_ordinary + ltcg + state, so:
            #   Fed+FICA          = federal_ordinary + ltcg + fica         = fed - state + fica
            #   Fed+State         = federal_ordinary + ltcg + state        = fed  (already includes state)
            #   Fed+State+IRMAA   = federal_ordinary + ltcg + state + irm  = fed + irm
            "rate_fed_fica":        ((fed - state + fica) / agi * 100) if agi > 0 else 0.0,
            "rate_fed_state":       (fed                  / agi * 100) if agi > 0 else 0.0,
            "rate_fed_state_irmaa": ((fed + irm)          / agi * 100) if agi > 0 else 0.0,
            # Per-year income series (for stacked bar)
            "wages":           _val(row, "Wages"),
            "ss_benefits":     _val(row, "SS Benefits"),
            "trad_cash":       _val(row, "Trad→\nCash") + _val(row, "Trad→\nBrok"),
            "roth_cash":       _val(row, "Roth→\nCash"),
            "brok_cash":       _val(row, "Brok→\nCash"),
            "rmd":             _val(row, "RMD"),
        })

    def _avg(key: str) -> float:
        vals = [r[key] for r in years_data if r["agi"] > 0]
        return sum(vals) / len(vals) if vals else 0.0

    avg_fed_fica            = _avg("rate_fed_fica")
    avg_fed_state           = _avg("rate_fed_state")
    avg_fed_state_irmaa     = _avg("rate_fed_state_irmaa")

    # Income sources totals (for donut)
    income_sources = {
        "Wages":                   float(col("Wages").sum()),
        "Social Security":         float(col("SS Benefits").sum()),
        "Traditional Withdrawals": float((col("Trad→\nCash") + col("Trad→\nBrok")).sum()),
        "Roth Conversions":        float(col("Trad→\nRoth").sum()),
        "Roth Withdrawals":        float(col("Roth→\nCash").sum()),
        "Brokerage Withdrawals":   float(col("Brok→\nCash").sum()),
        "RMDs":                    float(col("RMD").sum()),
    }

    # Projected balances series (moved here from Long-Term Plan)
    bal_years = [int(y) for y in balances_df["Year"].tolist()]
    balances = {
        "years":       bal_years,
        "cash":        [_jsonable(v) for v in bcol("Cash").tolist()],
        "taxable":     [_jsonable(v) for v in bcol("Taxable").tolist()],
        "traditional": [_jsonable(v) for v in bcol("Traditional").tolist()],
        "roth":        [_jsonable(v) for v in bcol("Roth").tolist()],
        "daf":         [_jsonable(v) for v in bcol("DAF").tolist()],
    }

    return {
        "summary": {
            "total_federal":      _jsonable(fed),
            "total_state":        _jsonable(state),
            "total_irmaa":        _jsonable(irmaa),
            "total_payroll":      _jsonable(payroll),
            "total_taxes":              _jsonable(total_taxes),
            "avg_fed_fica":             _jsonable(avg_fed_fica),
            "avg_fed_state":            _jsonable(avg_fed_state),
            "avg_fed_state_irmaa":      _jsonable(avg_fed_state_irmaa),
            "ss_age":             cfg.get("person1_ss_age", 70),
            "max_roth_rate":      cfg.get("rate", 0.06) * 100,
            "rate_of_return":     cfg.get("rate", 0.06) * 100,
        },
        "income_sources": {k: _jsonable(v) for k, v in income_sources.items() if v and v > 0},
        "years":    years_data,
        "balances": balances,
    }


# ---------------------------------------------------------------------------
# Income & Expense breakdown
# ---------------------------------------------------------------------------

def income_expense(
    start_year: int | None = None,
    end_year: int = END_YEAR_DEFAULT,
) -> dict[str, Any]:
    strategy_df, _, _ = _build_strategy(start_year, end_year)

    def col(name: str) -> "pd.Series":
        return strategy_df[name] if name in strategy_df.columns else pd.Series(0.0, index=strategy_df.index)

    years = [int(y) for y in strategy_df["Year"].tolist()]
    income = {
        "years": years,
        "wages":        [_jsonable(v) for v in col("Wages").tolist()],
        "ss_benefits":  [_jsonable(v) for v in col("SS Benefits").tolist()],
        "trad_cash":    [_jsonable(v) for v in (col("Trad→\nCash") + col("Trad→\nBrok")).tolist()],
        "roth_cash":    [_jsonable(v) for v in col("Roth→\nCash").tolist()],
        "brok_cash":    [_jsonable(v) for v in col("Brok→\nCash").tolist()],
        "rmd":          [_jsonable(v) for v in col("RMD").tolist()],
        "interest":     [_jsonable(v) for v in col("Interest Income").tolist()],
        "dividends":    [_jsonable(v) for v in col("Dividends").tolist()],
    }
    expenses = {
        "years": years,
        "living":       [_jsonable(v) for v in col("Expenses").tolist()],
        "healthcare":   [_jsonable(v) for v in col("Healthcare Cost").tolist()],
        "federal_tax":  [_jsonable(v) for v in col("Federal Tax").tolist()],
        "state_tax":    [_jsonable(v) for v in col("State Tax").tolist()],
        "irmaa":        [_jsonable(v) for v in col("IRMAA Penalty").tolist()],
        "daf":          [_jsonable(v) for v in col("DAF Contribution").tolist()],
    }
    return {"income": income, "expenses": expenses}


# ---------------------------------------------------------------------------
# Tax Strategy Recommendation Engine
# ---------------------------------------------------------------------------

def recommend_strategy(
    goal_id: str,
    horizon_years: int,
    start_year: int | None = None,
) -> dict[str, Any]:
    """
    Run the multi-candidate recommendation engine and return the winning plan.

    Args:
        goal_id:        Goal identifier (e.g. "minimize_lifetime_taxes")
        horizon_years:  5 or 20
        start_year:     First projection year (defaults to current year)

    Returns:
        Full recommendation response dict (see recommendation_engine.run_recommendation)
    """
    import datetime as _dt
    from strategy_core.recommendation_engine import run_recommendation
    from config import get_config_manager, reload_config

    reload_config()
    cfg = get_config_manager()

    effective_start = start_year or _dt.date.today().year
    rate = float(cfg.get("financial_assumptions", "expected_rate_of_return", 6) or 6) / 100
    end_year = effective_start + horizon_years - 1

    # Base kwargs mirror what _build_strategy() passes to the engine so that
    # the recommendation runs with the same assumptions as the live plan.
    base_kwargs: dict[str, Any] = {
        "growth_rate": 1 + rate,
        "expense_inflation_rate": float(
            cfg.get("financial_assumptions", "expense_inflation_rate", 3.0) or 3.0
        ) / 100,
        "person1_name": cfg.get("personal_info", "person1_name", "Person1"),
        "person2_name": cfg.get("personal_info", "person2_name", "Person2"),
        "max_conversion_rate": float(
            cfg.get("tax_strategy", "max_roth_conversion_tax_rate", 24) or 24
        ) / 100,
        "aca_optimize": bool(cfg.get("healthcare", "aca_marketplace_enrolled", False)),
        "ss_claiming_age": int(cfg.get("social_security", "person1_ssi_age", 70) or 70),
        "filing_status": str(
            cfg.get("tax_info", "filing_status", "married_filing_jointly") or "married_filing_jointly"
        ),
        "state": str(cfg.get("personal_info", "retirement_state", "FL") or "FL").upper(),
    }

    return run_recommendation(
        goal_id=goal_id,
        horizon_years=horizon_years,
        start_year=effective_start,
        base_kwargs=base_kwargs,
    )


def recommendation_goals(start_year: int | None = None) -> dict[str, Any]:
    """Return the list of available goals for the user's current stage."""
    import datetime as _dt
    from strategy_core.recommendation_goals import goals_as_dict_list
    from strategy_core.recommendation_engine import _current_stage_name

    effective_start = start_year or _dt.date.today().year
    stage = _current_stage_name(effective_start)
    return {
        "current_stage": stage,
        "goals": goals_as_dict_list(stage),
    }
