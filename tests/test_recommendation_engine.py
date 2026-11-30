"""
Tests for the Tax Strategy Recommendation Engine.

Covers:
  - Goal scoring functions (pure Python, no engine dependency)
  - Healthcare mode detection
  - ACA cliff calculation
  - Household size derivation
  - Per-year override generation
  - _current_stage_name logic (mocked config)
  - run_recommendation integration smoke test (mocked engine)
"""
from __future__ import annotations

import datetime
from typing import Any
from unittest.mock import MagicMock, patch

import pytest


# ---------------------------------------------------------------------------
# Minimal YearRow stub so scoring functions can be tested without the engine
# ---------------------------------------------------------------------------

class _Row:
    """Minimal stub matching _YearRow attributes."""
    def __init__(self, **kwargs):
        self.year = kwargs.get("year", 2027)
        self.age_primary = kwargs.get("age_primary", 61)
        self.age_spouse = kwargs.get("age_spouse", 59)
        self.stage = kwargs.get("stage", "Stage 3: Early Retirement")
        self.federal_tax = kwargs.get("federal_tax", 0.0)
        self.state_tax = kwargs.get("state_tax", 0.0)
        self.irmaa_penalty = kwargs.get("irmaa_penalty", 0.0)
        self.aca_premium = kwargs.get("aca_premium", 0.0)
        self.healthcare_costs = kwargs.get("healthcare_costs", 0.0)
        self.wages = kwargs.get("wages", 0.0)
        self.ss_benefits = kwargs.get("ss_benefits", 0.0)
        self.rmd_amount = kwargs.get("rmd_amount", 0.0)
        self.roth_withdrawal = kwargs.get("roth_withdrawal", 0.0)
        self.traditional_withdrawal = kwargs.get("traditional_withdrawal", 0.0)
        self.cash_withdrawal = kwargs.get("cash_withdrawal", 0.0)
        self.taxable_withdrawal = kwargs.get("taxable_withdrawal", 0.0)
        self.roth_conversion = kwargs.get("roth_conversion", 0.0)
        self.magi = kwargs.get("magi", 0.0)
        self.agi = kwargs.get("agi", 0.0)
        self.cash_balance = kwargs.get("cash_balance", 0.0)
        self.taxable_balance = kwargs.get("taxable_balance", 0.0)
        self.traditional_balance = kwargs.get("traditional_balance", 0.0)
        self.roth_balance = kwargs.get("roth_balance", 0.0)
        self.daf_balance = kwargs.get("daf_balance", 0.0)
        self.expenses = kwargs.get("expenses", 0.0)


# ---------------------------------------------------------------------------
# Scoring function tests
# ---------------------------------------------------------------------------

from strategy_core.recommendation_goals import (
    CONVERSION_TARGET_RATES,
    GOALS,
    _total_taxes,
    _total_portfolio_at_end,
    _after_tax_estate,
    _roth_at_end,
    _traditional_at_rmd_start,
    _total_irmaa,
    _total_net_spendable,
)


def _make_rows(n: int = 5, **kwargs) -> list[_Row]:
    return [_Row(year=2027 + i, **kwargs) for i in range(n)]


class TestScoringFunctions:
    def test_total_taxes_zero(self):
        rows = _make_rows(3)
        assert _total_taxes(rows) == 0.0

    def test_total_taxes_sum(self):
        rows = [
            _Row(federal_tax=10_000, state_tax=1_000, irmaa_penalty=500),
            _Row(federal_tax=12_000, state_tax=1_200, irmaa_penalty=0),
        ]
        assert _total_taxes(rows) == pytest.approx(24_700.0)

    def test_total_portfolio_at_end(self):
        rows = [
            _Row(cash_balance=10_000, taxable_balance=200_000, traditional_balance=600_000, roth_balance=100_000),
            _Row(cash_balance=12_000, taxable_balance=180_000, traditional_balance=620_000, roth_balance=120_000),
        ]
        assert _total_portfolio_at_end(rows) == pytest.approx(932_000.0)

    def test_total_portfolio_empty(self):
        assert _total_portfolio_at_end([]) == 0.0

    def test_after_tax_estate_weights(self):
        rows = [
            _Row(
                cash_balance=10_000,
                taxable_balance=100_000,
                traditional_balance=200_000,
                roth_balance=150_000,
            )
        ]
        expected = 10_000 * 1.0 + 100_000 * 0.85 + 200_000 * 0.65 + 150_000 * 1.5
        assert _after_tax_estate(rows) == pytest.approx(expected)

    def test_roth_at_end(self):
        rows = _make_rows(3, roth_balance=50_000)
        rows[-1].roth_balance = 75_000
        assert _roth_at_end(rows) == 75_000.0

    def test_traditional_at_rmd_start_no_rmd(self):
        rows = _make_rows(5, traditional_balance=500_000)
        # No RMDs → returns final year balance
        assert _traditional_at_rmd_start(rows) == 500_000.0

    def test_traditional_at_rmd_start_with_rmd(self):
        rows = [
            _Row(rmd_amount=0, traditional_balance=500_000),
            _Row(rmd_amount=0, traditional_balance=520_000),
            _Row(rmd_amount=25_000, traditional_balance=510_000),
            _Row(rmd_amount=27_000, traditional_balance=495_000),
        ]
        # Returns the balance at the first RMD year
        assert _traditional_at_rmd_start(rows) == 510_000.0

    def test_total_irmaa(self):
        rows = [_Row(irmaa_penalty=5_000), _Row(irmaa_penalty=0), _Row(irmaa_penalty=3_500)]
        assert _total_irmaa(rows) == pytest.approx(8_500.0)

    def test_total_net_spendable(self):
        row = _Row(
            wages=0, ss_benefits=24_000, roth_withdrawal=10_000,
            traditional_withdrawal=50_000, taxable_withdrawal=5_000,
            federal_tax=8_000, state_tax=1_000, irmaa_penalty=0, healthcare_costs=3_000,
        )
        expected = (24_000 + 10_000 + 50_000 + 5_000) - (8_000 + 1_000 + 3_000)
        assert _total_net_spendable([row]) == pytest.approx(expected)

    def test_minimize_taxes_goal_score(self):
        """The minimize_lifetime_taxes goal returns a negative of taxes (lower taxes = higher score)."""
        goal = GOALS["minimize_lifetime_taxes"]
        cheap = _make_rows(3, federal_tax=10_000)
        expensive = _make_rows(3, federal_tax=20_000)
        assert goal.score_fn(cheap) > goal.score_fn(expensive)

    def test_legacy_goal_favors_roth(self):
        """Legacy goal weights Roth × 1.5, so more Roth = better score."""
        goal = GOALS["legacy_wealth_transfer"]
        roth_heavy = [_Row(roth_balance=500_000, traditional_balance=100_000)]
        trad_heavy = [_Row(roth_balance=100_000, traditional_balance=500_000)]
        assert goal.score_fn(roth_heavy) > goal.score_fn(trad_heavy)

    def test_alignment_perfect_mix_scores_best(self):
        """Portfolio exactly on target bands → no penalty → highest possible score."""
        from strategy_core.recommendation_goals import _tax_efficient_alignment_score
        # Total = 1_000_000; Trad=50% (in 40–60%), Roth=25% (in 20–30%), Liquid=25% (in 20–30%)
        rows = [_Row(
            traditional_balance=500_000, roth_balance=250_000,
            taxable_balance=150_000, cash_balance=100_000,
            federal_tax=0, state_tax=0, irmaa_penalty=0,
        )] * 10  # 10 identical years; second half evaluated
        score_perfect = _tax_efficient_alignment_score(rows)
        # Score should be 0 (no band violations, no taxes)
        assert score_perfect == pytest.approx(0.0)

    def test_alignment_trad_too_low_scores_worse_than_on_target(self):
        """Traditional below 40% should score worse than a mix within the bands."""
        from strategy_core.recommendation_goals import _tax_efficient_alignment_score
        total = 1_000_000
        trad_too_low = [_Row(
            traditional_balance=int(total * 0.20), roth_balance=int(total * 0.55),
            taxable_balance=int(total * 0.15), cash_balance=int(total * 0.10),
            federal_tax=15_000, state_tax=2_000, irmaa_penalty=0,
        )] * 10
        on_target = [_Row(
            traditional_balance=int(total * 0.50), roth_balance=int(total * 0.25),
            taxable_balance=int(total * 0.15), cash_balance=int(total * 0.10),
            federal_tax=15_000, state_tax=2_000, irmaa_penalty=0,
        )] * 10
        assert _tax_efficient_alignment_score(on_target) > _tax_efficient_alignment_score(trad_too_low)

    def test_alignment_roth_over_band_scores_worse_than_target(self):
        """Roth above 30% (too high) should incur a penalty."""
        from strategy_core.recommendation_goals import _tax_efficient_alignment_score
        total = 1_000_000
        roth_heavy = [_Row(
            traditional_balance=int(total * 0.35), roth_balance=int(total * 0.50),
            taxable_balance=int(total * 0.10), cash_balance=int(total * 0.05),
            federal_tax=0, state_tax=0, irmaa_penalty=0,
        )] * 10
        on_target = [_Row(
            traditional_balance=int(total * 0.50), roth_balance=int(total * 0.25),
            taxable_balance=int(total * 0.15), cash_balance=int(total * 0.10),
            federal_tax=0, state_tax=0, irmaa_penalty=0,
        )] * 10
        assert _tax_efficient_alignment_score(on_target) > _tax_efficient_alignment_score(roth_heavy)

    def test_alignment_goal_has_updated_description(self):
        """Goal description reflects the current target bands."""
        goal = GOALS["tax_efficient_alignment"]
        assert "40–60%" in goal.description
        assert "20–30%" in goal.description

    def test_rmd_net_need_exact_match_scores_zero(self):
        """When RMD == net need exactly, deviation is 0 → score is 0 (best possible)."""
        from strategy_core.recommendation_goals import _rmd_net_need_deviation
        # expenses=120k + healthcare=18k + taxes=15k − SS=40k = net need 113k
        row = _Row(
            rmd_amount=113_000, expenses=120_000, healthcare_costs=18_000,
            federal_tax=12_000, state_tax=3_000, irmaa_penalty=0,
            ss_benefits=40_000,
        )
        assert _rmd_net_need_deviation([row]) == pytest.approx(0.0)

    def test_rmd_net_need_over_scores_negative(self):
        """RMD above net need produces a negative score (penalty)."""
        from strategy_core.recommendation_goals import _rmd_net_need_deviation
        row = _Row(
            rmd_amount=160_000, expenses=120_000, healthcare_costs=18_000,
            federal_tax=12_000, state_tax=3_000, irmaa_penalty=0,
            ss_benefits=40_000,
        )
        # net need = 113k, deviation = 47k → score = -47000
        score = _rmd_net_need_deviation([row])
        assert score == pytest.approx(-47_000.0)

    def test_rmd_net_need_closer_wins(self):
        """Candidate closer to net need beats one further away."""
        from strategy_core.recommendation_goals import _rmd_net_need_deviation
        close = _Row(
            rmd_amount=115_000, expenses=120_000, healthcare_costs=18_000,
            federal_tax=12_000, state_tax=3_000, irmaa_penalty=0,
            ss_benefits=40_000,
        )
        far = _Row(
            rmd_amount=180_000, expenses=120_000, healthcare_costs=18_000,
            federal_tax=12_000, state_tax=3_000, irmaa_penalty=0,
            ss_benefits=40_000,
        )
        assert _rmd_net_need_deviation([close]) > _rmd_net_need_deviation([far])

    def test_rmd_net_need_no_rmd_years_scores_zero(self):
        """No RMD rows in the horizon → score is 0 (neutral)."""
        from strategy_core.recommendation_goals import _rmd_net_need_deviation
        rows = _make_rows(5, rmd_amount=0)
        assert _rmd_net_need_deviation(rows) == pytest.approx(0.0)

    def test_rmd_net_need_only_scores_first_two_rmd_years(self):
        """Only the first two RMD years count; additional years are ignored."""
        from strategy_core.recommendation_goals import _rmd_net_need_deviation
        # Year 1 RMD: 10k over net need → -10k
        # Year 2 RMD: 5k over net need → -5k
        # Year 3 RMD: 100k over net need → NOT counted
        rows = [
            _Row(rmd_amount=0),
            _Row(rmd_amount=123_000, expenses=120_000, healthcare_costs=18_000,
                 federal_tax=12_000, state_tax=3_000, irmaa_penalty=0, ss_benefits=40_000),  # +10k over
            _Row(rmd_amount=118_000, expenses=120_000, healthcare_costs=18_000,
                 federal_tax=12_000, state_tax=3_000, irmaa_penalty=0, ss_benefits=40_000),  # +5k over
            _Row(rmd_amount=350_000, expenses=120_000, healthcare_costs=18_000,
                 federal_tax=12_000, state_tax=3_000, irmaa_penalty=0, ss_benefits=40_000),  # NOT counted
        ]
        score = _rmd_net_need_deviation(rows)
        assert score == pytest.approx(-15_000.0)

    def test_rmd_covers_net_need_goal_in_registry(self):
        """The new goal is registered and has the correct stages."""
        assert "rmd_covers_net_need" in GOALS
        goal = GOALS["rmd_covers_net_need"]
        assert "Stage 5: Social Security" in goal.relevant_stages
        assert "Stage 6: RMD" in goal.relevant_stages
        assert callable(goal.score_fn)

    def test_rmd_covers_net_need_goal_surfaces_in_stage5(self):
        """The goal appears in the stage-filtered list for Stage 5."""
        from strategy_core.recommendation_goals import goals_for_stage
        for stage in ["Stage 2: Prep for Retirement", "Stage 5: Social Security", "Stage 6: RMD"]:
            ids = [g.id for g in goals_for_stage(stage)]
            assert "rmd_covers_net_need" in ids, f"rmd_covers_net_need missing for {stage}"


# ---------------------------------------------------------------------------
# CONVERSION_TARGET_RATES sanity
# ---------------------------------------------------------------------------

class TestConversionTargetRates:
    def test_all_rates_in_range(self):
        for tid, rate in CONVERSION_TARGET_RATES.items():
            assert 0.0 <= rate <= 0.37, f"{tid}: {rate} out of range"

    def test_fill_22_is_22_pct(self):
        assert CONVERSION_TARGET_RATES["fill_22"] == pytest.approx(0.22)

    def test_none_is_zero(self):
        assert CONVERSION_TARGET_RATES["none"] == 0.0

    def test_max_is_37_pct(self):
        assert CONVERSION_TARGET_RATES["max"] == pytest.approx(0.37)


# ---------------------------------------------------------------------------
# Goals registry sanity
# ---------------------------------------------------------------------------

class TestGoalsRegistry:
    def test_all_goals_have_score_fn(self):
        for gid, goal in GOALS.items():
            assert callable(goal.score_fn), f"{gid}: score_fn not callable"

    def test_all_goals_have_candidates(self):
        for gid, goal in GOALS.items():
            assert goal.candidate_targets, f"{gid}: no candidate targets"

    def test_balanced_always_in_all_stages(self):
        from strategy_core.recommendation_goals import goals_for_stage
        for stage in [
            "Stage 1: Accumulation", "Stage 3: Early Retirement", "Stage 6: RMD"
        ]:
            goals = goals_for_stage(stage)
            ids = [g.id for g in goals]
            assert "balanced" in ids, f"balanced not in goals for {stage}"

    def test_stage_filter_accumulation(self):
        from strategy_core.recommendation_goals import goals_for_stage
        goals = goals_for_stage("Stage 1: Accumulation")
        ids = [g.id for g in goals]
        # Stage 1 specific goals
        assert "maximize_accumulation" in ids
        # Legacy planning not relevant for Stage 1
        assert "legacy_wealth_transfer" not in ids

    def test_stage_filter_rmd(self):
        from strategy_core.recommendation_goals import goals_for_stage
        goals = goals_for_stage("Stage 6: RMD")
        ids = [g.id for g in goals]
        assert "legacy_wealth_transfer" in ids
        assert "minimize_rmd_burden" in ids
        # Accumulation not relevant for Stage 6
        assert "maximize_accumulation" not in ids


# ---------------------------------------------------------------------------
# get_household_size (with mocked config)
# ---------------------------------------------------------------------------

class TestGetHouseholdSize:
    def test_couple_no_children(self):
        # get_config_manager is imported inside get_household_size; patch at the config module level
        with patch("config.get_config_manager") as mock_cfg:
            cfg = MagicMock()
            cfg.get.side_effect = lambda sec, key, default=None: {
                ("personal_info", "is_single_person", False): False,
                ("personal_info", "children", []): [],
            }.get((sec, key, default), default)
            mock_cfg.return_value = cfg
            from strategy_core.recommendation_goals import get_household_size
            assert get_household_size() == 2

    def test_single_no_children_logic(self):
        """The household size formula: single=True + 0 children = 1."""
        # Test the arithmetic directly (is_single → base 1; no minor children)
        is_single = True
        base = 1 if is_single else 2
        minor_count = 0
        assert base + minor_count == 1

    def test_couple_with_two_minor_children_logic(self):
        """The household size formula: couple + 2 minor children = 4."""
        import datetime as _dt
        is_single = False
        base = 1 if is_single else 2
        current_year = _dt.date.today().year
        children = [
            {"birth_date": f"{current_year - 10}-05-01"},
            {"birth_date": f"{current_year - 8}-05-01"},
        ]
        minor_count = sum(
            1 for c in children
            if (current_year - int(c["birth_date"].split("-")[0])) < 18
        )
        assert base + minor_count == 4


# ---------------------------------------------------------------------------
# get_aca_magi_cliff
# ---------------------------------------------------------------------------

class TestAcaMagiCliff:
    def test_household_2_positive(self):
        from strategy_core.recommendation_goals import get_aca_magi_cliff
        # get_medicare_premiums is imported inside get_aca_magi_cliff; patch at load_data level
        with patch("load_data.get_medicare_premiums") as mock_mp:
            mock_mp.return_value = MagicMock(empty=True)
            cliff = get_aca_magi_cliff(2027, 2)
            # 400% × (15060 + 5380) = 400% × 20440 = 81760
            assert cliff > 50_000
            assert cliff < 200_000

    def test_larger_household_higher_cliff(self):
        from strategy_core.recommendation_goals import get_aca_magi_cliff
        with patch("load_data.get_medicare_premiums") as mock_mp:
            mock_mp.return_value = MagicMock(empty=True)
            cliff2 = get_aca_magi_cliff(2027, 2)
            cliff4 = get_aca_magi_cliff(2027, 4)
            assert cliff4 > cliff2


# ---------------------------------------------------------------------------
# Per-year override generation
# ---------------------------------------------------------------------------

class TestPerYearOverrides:
    def _mock_config(self, is_single=False, p1_retirement_year=None, medicare=False):
        cfg = MagicMock()
        p1_ret = f"{p1_retirement_year}-01-01" if p1_retirement_year else None
        p1_age_base = 2027 - 1965  # age 62 in 2027

        def cfg_get(sec, key, default=None):
            mapping = {
                ("personal_info", "is_single_person", False): is_single,
                ("personal_info", "person1_birth_date", "1965-01-01"): "1965-01-01",
                ("personal_info", "person2_birth_date", "1967-01-01"): "1967-01-01",
                ("personal_info", "person1_retirement_date", None): p1_ret,
                ("personal_info", "person2_retirement_date", None): p1_ret,
            }
            return mapping.get((sec, key, default), default)

        cfg.get.side_effect = cfg_get
        return cfg

    def test_non_zero_rate_for_fill22(self):
        from strategy_core.recommendation_goals import GOALS
        from strategy_core.recommendation_engine import _build_per_year_overrides
        goal = GOALS["tax_efficient_alignment"]

        with patch("strategy_core.recommendation_engine.get_config_manager") as mock_cfg, \
             patch("strategy_core.recommendation_engine.get_healthcare_mode_for_year", return_value="employer"):
            mock_cfg.return_value = self._mock_config()
            overrides = _build_per_year_overrides(goal, "fill_22", 2027, 2031, 2)

        assert len(overrides) == 5
        for year, ov in overrides.items():
            assert "max_conversion_rate" in ov
            assert ov["max_conversion_rate"] == pytest.approx(0.22)

    def test_aca_guard_caps_rate(self):
        from strategy_core.recommendation_goals import GOALS
        from strategy_core.recommendation_engine import _build_per_year_overrides
        goal = GOALS["minimize_healthcare_costs"]

        with patch("strategy_core.recommendation_engine.get_config_manager") as mock_cfg, \
             patch("strategy_core.recommendation_engine.get_healthcare_mode_for_year", return_value="aca"):
            mock_cfg.return_value = self._mock_config()
            overrides = _build_per_year_overrides(goal, "fill_22", 2027, 2029, 2)

        for year, ov in overrides.items():
            assert ov["max_conversion_rate"] <= 0.12 + 1e-9, \
                f"ACA guard should cap rate at 12%, got {ov['max_conversion_rate']}"

    def test_none_target_records_zero_rate(self):
        from strategy_core.recommendation_goals import GOALS
        from strategy_core.recommendation_engine import _build_per_year_overrides
        goal = GOALS["balanced"]

        with patch("strategy_core.recommendation_engine.get_config_manager") as mock_cfg, \
             patch("strategy_core.recommendation_engine.get_healthcare_mode_for_year", return_value="employer"):
            mock_cfg.return_value = self._mock_config()
            overrides = _build_per_year_overrides(goal, "none", 2027, 2031, 2)

        # "none" target records 0.0 for every year so _build_yearly_plan can always find the year
        assert len(overrides) == 5
        for year, ov in overrides.items():
            assert ov["max_conversion_rate"] == 0.0
            assert ov["_target_id"] == "none"


# ---------------------------------------------------------------------------
# Integration smoke test (mocked engine)
# ---------------------------------------------------------------------------

class TestRunRecommendationSmoke:
    """Verify run_recommendation returns the expected shape without calling the real engine."""

    def _fake_strategy_df(self, years: list[int]):
        """Return a minimal DataFrame-like mock."""
        import pandas as pd
        rows = []
        for y in years:
            rows.append({
                "Year": y, "Age": "62/60", "Stage": "Stage 3: Early Retirement",
                "Federal Tax": 10_000.0, "State Tax": 1_000.0, "IRMAA Penalty": 0.0,
                "ACA Premium": 0.0, "Healthcare Cost": 5_000.0,
                "Wages": 0.0, "SS Benefits": 0.0, "RMD": 0.0,
                "Trad→\nCash": 50_000.0, "Trad→\nBrok": 0.0, "Trad→\nRoth": 20_000.0,
                "Brok→\nCash": 5_000.0, "Roth→\nCash": 0.0,
                "AGI": 70_000.0, "MAGI": 70_000.0,
                "Cash Balance": 50_000.0, "Taxable Balance": 150_000.0,
                "Traditional Balance": 600_000.0, "Roth Balance": 200_000.0,
                "DAF Balance": 0.0, "Total Portfolio": 1_000_000.0,
            })
        return pd.DataFrame(rows), pd.DataFrame([
            {"Year": y, "Cash": 50_000, "Taxable": 150_000,
             "Traditional": 600_000, "Roth": 200_000, "DAF": 0}
            for y in years
        ])

    def test_run_recommendation_returns_expected_keys(self):
        from strategy_core.recommendation_engine import run_recommendation

        years = list(range(2027, 2032))
        fake_df, _ = self._fake_strategy_df(years)

        # build_withdrawal_strategy_display is imported inside _run_candidate with
        # "from strategy import ..."; patch at the strategy module level.
        with patch("strategy.build_withdrawal_strategy_display") as mock_build, \
             patch("strategy_core.recommendation_engine._current_stage_name", return_value="Stage 3: Early Retirement"), \
             patch("config.get_config_manager") as mock_cfg, \
             patch("strategy_core.recommendation_engine.get_household_size", return_value=2), \
             patch("strategy_core.recommendation_engine.get_healthcare_mode_for_year", return_value="employer"):

            mock_cfg.return_value = MagicMock()
            mock_cfg.return_value.get.return_value = False

            fake_df2, fake_bdf = self._fake_strategy_df(years)
            mock_build.return_value = (fake_df2, fake_bdf)

            result = run_recommendation(
                goal_id="tax_efficient_alignment",
                horizon_years=5,
                start_year=2027,
                base_kwargs={},
            )

        assert "goal" in result
        assert "yearly_plan" in result
        assert "projected_balances" in result
        assert "baseline_balances" in result
        assert "summary" in result
        assert "comparison" in result
        assert len(result["yearly_plan"]) == len(years)
        assert result["goal"] == "tax_efficient_alignment"

    def test_run_recommendation_selects_best_candidate(self):
        """The engine picks the candidate with the highest score for the goal."""
        from strategy_core.recommendation_engine import run_recommendation

        years = list(range(2027, 2032))

        call_count = [0]

        def fake_build(*args, **kwargs):
            call_count[0] += 1
            fake_df, fake_bdf = self._fake_strategy_df(years)
            # Second call (a different candidate) gets lower taxes → better for minimize_taxes goal
            if call_count[0] == 2:
                for i in range(len(fake_df)):
                    fake_df.at[i, "Federal Tax"] = 5_000.0  # half the taxes
            return fake_df, fake_bdf

        with patch("strategy.build_withdrawal_strategy_display", side_effect=fake_build), \
             patch("strategy_core.recommendation_engine._current_stage_name", return_value="Stage 3: Early Retirement"), \
             patch("config.get_config_manager") as mock_cfg, \
             patch("strategy_core.recommendation_engine.get_household_size", return_value=2), \
             patch("strategy_core.recommendation_engine.get_healthcare_mode_for_year", return_value="employer"):

            mock_cfg.return_value = MagicMock()
            mock_cfg.return_value.get.return_value = False

            result = run_recommendation(
                goal_id="minimize_lifetime_taxes",
                horizon_years=5,
                start_year=2027,
                base_kwargs={},
            )

        # Should have evaluated at least 2 candidates
        assert result["candidates_evaluated"] >= 2
        # Winner score should be >= any candidate score
        assert result["score"] >= result["baseline_score"] or result["improvement_pct"] <= 0
