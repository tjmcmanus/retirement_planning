"""
Stage 5: Social Security (SS + Medicare, Pre-RMD)

Refactored implementation using BaseLifeStageStrategy with dependency injection.
Handles the Social Security stage with Medicare but before RMDs begin.

This file is Part 1 of 2 - Core structure and main calculation flow.
"""

import logging
from typing import Any, Optional, Tuple, Dict
from datetime import datetime

from salt_cap import salt_cap_for

from ..base_strategy import BaseLifeStageStrategy
from ..interfaces import ITaxCalculator, IAccountManager
from ..models import PortfolioBalances, YearlyStrategy
from ..agi_calculator import AGICalculator
from ..january_bracket_fill_strategy import JanuaryBracketFillStrategy
from .stage6_rmd import get_rmd_age

logger = logging.getLogger(__name__)

# Constants
MEDICARE_AGE = 65
TAXABLE_SS_RATE = 0.85  # Up to 85% of SS benefits are taxable
BROKERAGE_LTCG_RATIO = 0.60  # Fallback: 60% LTCG
BROKERAGE_COST_BASIS_RATIO = 0.40  # Fallback: 40% cost basis


class Stage5SocialSecurity(BaseLifeStageStrategy):
    """
    Stage 5: Social Security (SS + Medicare, Pre-RMD)
    
    - Collecting Social Security benefits
    - On Medicare (IRMAA considerations with 2-year lookback)
    - Continue strategic Roth conversions with BETR optimization
    - Balance SS taxation (up to 85% taxable based on combined income)
    - Multi-constraint optimization (SS income + IRMAA + ACA subsidies)
    - RMD planning outlook (years until RMDs and projected impact)
    - DAF optimization with conversion enhancement
    - Standard deduction optimization (90% target with ordinary income)
    """
    
    def __init__(
        self,
        tax_calculator: Optional[ITaxCalculator] = None,
        account_manager: Optional[IAccountManager] = None
    ):
        """
        Initialize Stage 5 Social Security strategy.
        
        Args:
            tax_calculator: Tax calculator for tax computations
            account_manager: Account manager for withdrawals/conversions
        """
        super().__init__(
            name="Stage 5: Social Security",
            description="Collecting SS + Medicare, pre-RMD optimization",
            tax_calculator=tax_calculator,
            account_manager=account_manager
        )
    
    def applies(
        self,
        age_primary: int,
        age_spouse: int,
        year: int,
        has_wages: bool,
        has_ss: bool
    ) -> bool:
        """
        Determine if this strategy applies.
        
        Stage 5 applies when collecting SS but before RMDs.
        Uses the OLDER spouse's age for RMD threshold (conservative approach).
        
        Args:
            age_primary: Primary person's age
            age_spouse: Spouse's age
            year: Current year
            has_wages: Whether there is wage income
            has_ss: Whether Social Security has started
            
        Returns:
            True if collecting SS and older spouse is under RMD age
        """
        older_age = max(age_primary, age_spouse)
        # RMD age depends on birth year (SECURE 2.0): 73 if born 1951–1959, 75 if born 1960+
        birth_year_primary = year - age_primary
        birth_year_spouse = year - age_spouse
        rmd_age = get_rmd_age(max(birth_year_primary, birth_year_spouse))  # older person drives threshold
        return (not has_wages and has_ss and older_age < rmd_age)
    
    def calculate_strategy(
        self,
        year: int,
        balances: PortfolioBalances,
        expenses: float,
        **kwargs: Any
    ) -> YearlyStrategy:
        """
        Calculate withdrawal strategy for Social Security stage.
        
        Key features:
        - SS taxation calculation (up to 85% taxable based on combined income)
        - IRMAA optimization with 2-year lookback
        - Multi-constraint Roth conversion (SS + IRMAA + ACA)
        - BETR-optimized conversions with fallback
        - DAF optimization with conversion enhancement
        - Standard deduction optimization (90% target)
        - RMD planning outlook
        
        Args:
            year: Current year
            balances: Current portfolio balances
            expenses: Annual expenses
            **kwargs: Additional parameters including:
                - age_primary, age_spouse: Ages
                - ss_benefits: Social Security benefits
                - prior_magi: MAGI from 2 years ago (for IRMAA)
                - filing_status: Tax filing status
                - brokerage_account: BrokerageAccount object
                - growth_rate: Portfolio growth rate
                - start_year: Simulation start year
                - max_conversion_rate: Maximum conversion tax rate
                
        Returns:
            YearlyStrategy with all calculations
        """
        # Validate dependencies
        self._validate_dependencies()
        
        # Extract parameters
        age_primary = kwargs.get('age_primary', 0)
        age_spouse = kwargs.get('age_spouse', 0)
        ss_benefits = kwargs.get('ss_benefits', 0.0)
        prior_magi = kwargs.get('prior_magi', 0.0)
        filing_status = kwargs.get('filing_status', 'married_filing_jointly')
        state = kwargs.get('state')  # None → calculate_state_tax reads config
        brokerage_account = kwargs.get('brokerage_account')
        growth_rate = kwargs.get('growth_rate', 1.07)
        start_year = kwargs.get('start_year', year)
        max_conversion_rate = kwargs.get('max_conversion_rate', 0.24)
        _daf_carryforward_prior = float(kwargs.get('daf_carryforward_prior', 0.0))
        
        logger.debug(f"Stage 5 (SS) calculation for year {year}, SS=${ss_benefits:,.2f}")
        
        # Create base strategy object
        strategy = self._create_yearly_strategy(
            year, age_primary, age_spouse, balances
        )
        
        # Get standard deduction and tax data
        std_deduction = self._get_standard_deduction(year, filing_status)
        
        # Calculate minimum ordinary income target (90% of standard deduction)
        min_ordinary_income_target = std_deduction * 0.90
        
        # Calculate IRMAA penalty
        irmaa_penalty = self._calculate_irmaa_penalty(
            prior_magi, age_primary, age_spouse, year
        )

        # Calculate full healthcare costs (Medicare + IRMAA + Medigap + OOP + LTC)
        # irmaa_penalty and aca_premium are kept separately for rebalancing/conversion logic;
        # healthcare_total is the comprehensive figure stored on the strategy for reporting.
        try:
            from strategy import calculate_total_healthcare_costs, get_health_status_from_config
            _health_status = get_health_status_from_config()
            healthcare_total, _hc_breakdown = calculate_total_healthcare_costs(
                age_primary=age_primary,
                age_spouse=age_spouse,
                magi_two_years_ago=prior_magi,
                year=year,
                filing_status=filing_status,
                health_status=_health_status,
                has_medigap=True
            )
            logger.info(f"Stage 5: Total healthcare costs=${healthcare_total:,.2f} "
                        f"(IRMAA=${irmaa_penalty:,.2f}, health_status={_health_status})")
        except Exception as e:
            logger.warning(f"Stage 5: Could not calculate full healthcare costs, falling back: {e}")
            healthcare_total = irmaa_penalty  # aca_premium not yet computed; added below if needed

        # Calculate buffer needs
        cash_need, taxable_need = self._calculate_buffer_needs(
            expenses, year, start_year, balances
        )
        
        # Initialize LTCG tracking
        ltcg_harvested = 0.0
        basis_returned = 0.0
        
        # Calculate preliminary taxable SS with conservative conversion estimate
        conservative_conversion_estimate = self._estimate_conversion_amount(
            max_conversion_rate, std_deduction, year
        )
        
        taxable_ss = self._calculate_ss_taxation(
            ss_benefits, conservative_conversion_estimate, filing_status
        )
        
        logger.debug(f"SS taxation (preliminary): ${ss_benefits:,.0f} → ${taxable_ss:,.0f} taxable "
                    f"({taxable_ss/ss_benefits*100 if ss_benefits > 0 else 0:.1f}%)")
        
        # Add SS benefits to cash
        balances_with_ss = PortfolioBalances(
            cash=balances.cash + ss_benefits,
            taxable=balances.taxable,
            traditional=balances.traditional,
            roth=balances.roth,
            daf=balances.daf
        )
        
        # Calculate preliminary tax estimate
        preliminary_tax = self._calculate_preliminary_tax(
            taxable_ss, ltcg_harvested, conservative_conversion_estimate,
            std_deduction, year, filing_status
        )
        
        # Calculate ACA premium
        aca_premium = self._calculate_aca_premium(year, age_primary, age_spouse)
        
        # Calculate anticipated buffer needs
        anticipated_needs = self._calculate_anticipated_buffer_needs(
            balances_with_ss, expenses, age_primary, preliminary_tax,
            irmaa_penalty, aca_premium, brokerage_account
        )
        
        logger.debug(f"Anticipated buffer needs: Trad→Cash=${anticipated_needs['traditional_to_cash']:,.0f}, "
                    f"Trad→Brok=${anticipated_needs['traditional_to_brokerage']:,.0f}")
        
        # Calculate current income for conversion calculation
        current_income = (taxable_ss +
                         anticipated_needs['traditional_to_cash'] +
                         anticipated_needs['traditional_to_brokerage'])
        
        # Check ACA subsidy considerations
        aca_info = self._check_aca_subsidy_constraints(
            age_primary, age_spouse, current_income, std_deduction
        )
        
        # Find IRMAA headroom
        irmaa_headroom = self._calculate_irmaa_headroom(
            prior_magi, current_income, std_deduction, year
        )
        
        # Calculate available Traditional for conversion
        available_for_conversion = (balances.traditional -
                                   anticipated_needs['traditional_to_cash'] -
                                   anticipated_needs['traditional_to_brokerage'])
        
        logger.info(f"Stage 5 Conversion Inputs: current_income=${current_income:,.0f}, "
                   f"available_for_conversion=${available_for_conversion:,.0f}")
        
        # Calculate optimal Roth conversion with BETR
        roth_conversion, optimal_amount = self._calculate_optimal_roth_conversion(
            available_for_conversion, current_income, max_conversion_rate,
            irmaa_headroom, aca_info, balances, age_primary, year, growth_rate,
            std_deduction, filing_status
        )
        
        logger.debug(f"Roth conversion: ${roth_conversion:,.2f}")
        
        # Recalculate preliminary tax with conversion
        preliminary_tax_with_conv = self._calculate_preliminary_tax(
            taxable_ss, ltcg_harvested, roth_conversion,
            std_deduction, year, filing_status
        )
        
        # ── PHASE 1: FUND SPENDING ─────────────────────────────────────────
        # Use January strategy to determine spending shortfall and Traditional→Cash withdrawal
        _jan_plan = self._plan_january_bracket_fill_withdrawal(
            year=year,
            pnc_savings_balance=balances_with_ss.cash,
            annual_expenses=expenses,
            aca_premium=aca_premium,
            age_primary=age_primary,
            age_spouse=age_spouse,
            filing_status=filing_status,
        )
        
        # Extract spending withdrawal from January plan (shortfall only, no conversion)
        _jan_spending_withdrawal = 0.0
        if _jan_plan is not None:
            _jan_spending_withdrawal = _jan_plan['pnc_shortfall']
            self._log_decision(
                strategy,
                'tax_strategy',
                'January Strategy - Spending Phase',
                f'Traditional withdrawal for spending: ${_jan_spending_withdrawal:,.0f}',
                f'PNC shortfall (spending + ACA) requires Traditional withdrawal of ${_jan_spending_withdrawal:,.0f} '
                f'to supplement existing cash.',
                spending_withdrawal=_jan_spending_withdrawal,
            )
        

        
        # ── Traditional → Brokerage pre-fund (Direct Indexing seed) ────────
        # Scheduled distribution this year: move it to Brokerage (zero-gain lot),
        # suppress the Roth conversion, and include it in the tax estimate.
        balances_with_ss, _prefund_amount = self._apply_trad_prefund(
            strategy, year, age_primary, balances_with_ss,
            anticipated_needs['traditional_to_cash'] + anticipated_needs['traditional_to_brokerage'],
            _jan_spending_withdrawal,
            brokerage_account,
        )
        if _prefund_amount > 0:
            roth_conversion = 0.0
            preliminary_tax_with_conv = self._calculate_preliminary_tax(
                taxable_ss, ltcg_harvested, _prefund_amount,
                std_deduction, year, filing_status
            )

        # Calculate DAF contribution — use effective taxable (brokerage + usable cash)
        # so the sufficiency check honours the 60-day rollover setting.
        _eff_taxable_daf_s5 = self._effective_taxable_for_conversion(
            brokerage_balance=balances_with_ss.taxable,
            cash_balance=balances_with_ss.cash,
            safety_reserve=self._get_safety_reserve(),
        )
        daf_contribution, daf_tax_excess = self._calculate_daf_contribution(
            age_primary, age_spouse, std_deduction, taxable_ss, year,
            filing_status, _eff_taxable_daf_s5
        )
        
        # DAF optimization: enhance Roth conversion with DAF tax space
        # (skipped in a pre-fund year: no Roth conversion is performed)
        daf_enhanced_conversion = 0.0 if _prefund_amount > 0 else self._calculate_daf_enhanced_conversion(
            daf_contribution, daf_tax_excess, roth_conversion,
            available_for_conversion, irmaa_headroom, aca_info,
            current_income, max_conversion_rate, std_deduction, year
        )
        
        if daf_enhanced_conversion > 0:
            roth_conversion += daf_enhanced_conversion
            logger.info(f"Year {year}: DAF optimization - increased Roth conversion by ${daf_enhanced_conversion:,.0f}")
        
        # Apply spending withdrawal directly so rebalance_accounts sees pre-funded cash
        _jan_trad_to_cash = 0.0
        if _jan_spending_withdrawal > 0:
            # Apply spending withdrawal only (no conversion tax here)
            _jan_trad_to_cash = min(
                _jan_spending_withdrawal,
                balances_with_ss.traditional
            )
            if _jan_trad_to_cash > 0:
                balances_with_ss = PortfolioBalances(
                    cash=balances_with_ss.cash + _jan_trad_to_cash,
                    taxable=balances_with_ss.taxable,
                    traditional=balances_with_ss.traditional - _jan_trad_to_cash,
                    roth=balances_with_ss.roth,
                    daf=balances_with_ss.daf,
                    traditional_person1=balances_with_ss.traditional_person1,
                    traditional_person2=balances_with_ss.traditional_person2,
                )
                logger.info(
                    f"Year {year} Stage 5 [Phase 1 - Spending]: "
                    f"Traditional→Cash ${_jan_trad_to_cash:,.0f} "
                    f"(spending shortfall), "
                    f"Roth conversion Phase 2: ${roth_conversion:,.0f}"
                )
        
        # Subtract DAF from brokerage before rebalancing (HIFO lot removal)
        balances_for_rebalance = balances_with_ss
        if daf_contribution > 0:
            try:
                from strategy import apply_daf_to_brokerage_account
                balances_for_rebalance = apply_daf_to_brokerage_account(
                    balances_with_ss, daf_contribution, year, brokerage_account
                )
            except ImportError:
                balances_for_rebalance = PortfolioBalances(
                    cash=balances_with_ss.cash,
                    taxable=max(0.0, balances_with_ss.taxable - daf_contribution),
                    traditional=balances_with_ss.traditional,
                    roth=balances_with_ss.roth,
                    daf=balances_with_ss.daf,
                )
            logger.info(f"Year {year}: DAF HIFO donation ${daf_contribution:,.0f} from Brokerage")
        
        # Execute account rebalancing
        new_balances, transactions = self._execute_rebalancing(
            balances_for_rebalance, expenses, roth_conversion, year, age_primary,
            preliminary_tax_with_conv, irmaa_penalty, aca_premium, brokerage_account
        )
        
        self._merge_prefund_transactions(transactions, _prefund_amount)

        # ── PHASE 1 RECORDED: merge January Traditional→Cash into transaction log ──
        # _execute_rebalancing only knows about transfers it made; add the pre-funded
        # spending withdrawal so the year-by-year report shows the correct amount.
        if _jan_trad_to_cash > 0:
            transactions['traditional_to_cash'] = (
                transactions.get('traditional_to_cash', 0.0) + _jan_trad_to_cash
            )
            transactions['cash_replenishment'] = (
                transactions.get('cash_replenishment', 0.0) + _jan_trad_to_cash
            )
        

        
        # Ensure 90% standard deduction target met
        new_balances, transactions = self._ensure_standard_deduction_target(
            strategy, new_balances, transactions, taxable_ss, roth_conversion,
            min_ordinary_income_target, std_deduction, year
        )
        
        # Apply growth
        new_balances = PortfolioBalances(
            cash=new_balances.cash,
            taxable=new_balances.taxable * growth_rate,
            traditional=new_balances.traditional * growth_rate,
            roth=new_balances.roth * growth_rate,
            daf=new_balances.daf * growth_rate
        )

        # Deduct annual charitable grant from DAF (grants paid out each year)
        new_balances = self._deduct_daf_annual_grant(new_balances, year, start_year)

        # ── FINAL TAX CALCULATION VIA AGICalculator ───────────────────────────
        # Recalculate taxable SS using actual (post-rebalancing) income, then
        # delegate all AGI / deduction / DAF / LTCG / federal / state tax
        # arithmetic to AGICalculator — the same IRC-compliant path used by
        # Stages 3 & 4.
        trad_withdrawal = transactions['traditional_to_cash'] + transactions['traditional_to_brokerage']
        brokerage_ltcg = transactions.get('brokerage_ltcg', 0.0)
        total_ltcg = ltcg_harvested + brokerage_ltcg

        # Final taxable SS: re-derive with actual trad + roth + ltcg as combined income
        taxable_ss = self._calculate_ss_taxation(
            ss_benefits, trad_withdrawal + roth_conversion + total_ltcg, filing_status
        )
        logger.debug(f"SS taxation (final): ${ss_benefits:,.0f} → ${taxable_ss:,.0f} taxable")

        _agi_calc = AGICalculator(tax_calculator=self.tax_calculator)
        _property_tax = self._get_property_tax_from_config() if hasattr(self, '_get_property_tax_from_config') else 0.0
        tax_result = _agi_calc.calculate_agi_and_taxes(
            year=year,
            filing_status=filing_status,
            age_primary=age_primary,
            age_spouse=age_spouse,
            traditional_withdrawal=trad_withdrawal,
            roth_conversion=roth_conversion,
            brokerage_ltcg=total_ltcg,
            brokerage_basis=0.0,
            daf_fmv=daf_contribution,
            state=state or 'PA',
            property_tax=_property_tax,
            daf_carryforward_prior=_daf_carryforward_prior,
            ss_benefits=ss_benefits,
            taxable_ss=taxable_ss,
        )

        agi        = tax_result['agi_pre_deduction']
        magi       = agi
        federal_tax = tax_result['federal_ordinary_tax']
        cg_tax     = tax_result['ltcg_tax']
        state_tax  = tax_result['state_tax']
        total_tax  = tax_result['total_tax']
        _daf_deductible_s5 = tax_result['daf_deductible_this_year']

        # Credit DAF balance now that we have the final contribution amount
        if daf_contribution > 0:
            new_balances = PortfolioBalances(
                cash=new_balances.cash,
                taxable=new_balances.taxable,
                traditional=new_balances.traditional,
                roth=new_balances.roth,
                daf=new_balances.daf + daf_contribution,
            )

        # Deduct state tax from cash balance
        new_balances = self._deduct_tax_from_balances(new_balances, state_tax, "State Tax", year)
        logger.info(f"Year {year}: Deducted state tax ${state_tax:,.2f} from cash")

        if _daf_deductible_s5 > 0:
            logger.info(
                f"Year {year}: Federal tax reduced by DAF deduction "
                f"(deductible: ${_daf_deductible_s5:,.0f}, "
                f"carryforward: ${tax_result['daf_carryforward_new']:,.0f})"
            )
        
        # Get cost basis ratios
        if brokerage_account:
            brokerage_ltcg_ratio = brokerage_account.ltcg_ratio
            brokerage_basis_ratio = brokerage_account.basis_ratio
        else:
            brokerage_ltcg_ratio = BROKERAGE_LTCG_RATIO
            brokerage_basis_ratio = BROKERAGE_COST_BASIS_RATIO
        
        # Log key decisions
        self._log_ss_income(strategy, ss_benefits, taxable_ss)
        self._log_irmaa_assessment(strategy, irmaa_penalty, prior_magi, age_primary, age_spouse, irmaa_headroom, year)
        self._log_roth_conversion_decision(strategy, roth_conversion, optimal_amount, age_primary, age_spouse, aca_info, balances, year)
        self._log_rmd_planning_outlook(strategy, age_primary, age_spouse, roth_conversion, balances, year, growth_rate)
        
        if daf_contribution > 0 and daf_enhanced_conversion > 0:
            self._log_daf_conversion_enhancement(
                strategy, daf_contribution, daf_tax_excess, daf_enhanced_conversion,
                roth_conversion, irmaa_headroom, aca_info
            )
        
        # Populate strategy object
        strategy.wages = 0
        strategy.ss_benefits = ss_benefits
        strategy.rmd_amount = 0
        strategy.traditional_withdrawal = trad_withdrawal
        strategy.taxable_withdrawal = transactions['brokerage_to_cash']
        strategy.roth_withdrawal = transactions['roth_to_cash'] + transactions['roth_to_brokerage']
        strategy.roth_conversion = roth_conversion
        strategy.ltcg_harvested = total_ltcg
        strategy.daf_contribution = daf_contribution
        strategy.daf_deductible = _daf_deductible_s5

        # DAF tax strategy card — new contribution and/or carryforward active
        _s5_cf_new   = tax_result.get('daf_carryforward_new', 0.0)
        _s5_ded_type = tax_result.get('deduction_type', 'Standard')
        _s5_salt     = min(salt_cap_for(magi, year, filing_status), state_tax + _property_tax)
        if _daf_deductible_s5 > 0 or _daf_carryforward_prior > 0:
            self._log_daf_tax_strategy(
                strategy=strategy,
                year=year,
                agi=agi,
                daf_contribution=daf_contribution,
                daf_cf_prior=_daf_carryforward_prior,
                daf_deductible=_daf_deductible_s5,
                daf_30pct_limit=agi * 0.30,
                daf_cf_new=_s5_cf_new,
                salt=_s5_salt,
                state_tax=state_tax,
                property_tax=_property_tax,
                std_deduction=std_deduction,
                total_itemized=_daf_deductible_s5 + _s5_salt,
                using_itemized=(_s5_ded_type == 'Itemized'),
            )

        strategy.expenses = expenses
        strategy.agi = agi
        strategy.magi = magi
        strategy.federal_tax = total_tax
        strategy.ltcg_tax = cg_tax
        strategy.irmaa_penalty = irmaa_penalty
        strategy.aca_premium = aca_premium
        strategy.healthcare_costs = healthcare_total  # Full costs: Medicare + IRMAA + Medigap + OOP
        strategy.hc_oop = getattr(_hc_breakdown, 'out_of_pocket', 0.0)
        strategy.balances = new_balances
        strategy.state_tax = state_tax
        
        # Fund movement tracking
        strategy.cash_replenishment = transactions['cash_replenishment']
        strategy.brokerage_replenishment = transactions['brokerage_replenishment']
        strategy.traditional_to_cash = transactions['traditional_to_cash']
        strategy.traditional_to_brokerage = transactions['traditional_to_brokerage']
        strategy.brokerage_to_cash = transactions['brokerage_to_cash']
        strategy.roth_to_cash = transactions['roth_to_cash']
        strategy.roth_to_brokerage = transactions['roth_to_brokerage']
        strategy.conversion_executed = transactions['conversion_executed']
        
        # Cost basis tracking
        strategy.basis_returned = basis_returned
        strategy.brokerage_ltcg_ratio = brokerage_ltcg_ratio
        strategy.brokerage_basis_ratio = brokerage_basis_ratio
        
        return strategy

# Made with Bob

    
    # ==================== Helper Methods ====================
    
    def _get_standard_deduction(self, year: int, filing_status: str) -> float:
        """Get standard deduction for the year."""
        try:
            from load_data import get_std_deduction
            std_deduction_df = get_std_deduction(year, filing_status)
            return std_deduction_df.iloc[0]['deduction']
        except Exception as e:
            logger.warning(f"Could not get standard deduction: {e}")
            return 29200.0  # 2024 married filing jointly default
    
    def _calculate_irmaa_penalty(
        self,
        prior_magi: float,
        age_primary: int,
        age_spouse: int,
        year: int
    ) -> float:
        """Calculate IRMAA penalty based on prior MAGI."""
        try:
            from load_data import get_medicare_costs
            from calculations import calculate_irmma_penalty
            
            irmaa_brackets = get_medicare_costs(year)
            people_on_medicare = sum([age_primary >= MEDICARE_AGE, age_spouse >= MEDICARE_AGE])
            return calculate_irmma_penalty(prior_magi, irmaa_brackets, people_on_medicare)
        except Exception as e:
            logger.warning(f"Could not calculate IRMAA penalty: {e}")
            return 0.0
    
    def _calculate_buffer_needs(
        self,
        expenses: float,
        year: int,
        start_year: int,
        balances: PortfolioBalances
    ) -> Tuple[float, float]:
        """Calculate cash and taxable buffer needs."""
        try:
            from strategy import calculate_cash_buffer_targets, calculate_buffer_ramp_up
            
            cash_target, taxable_target = calculate_cash_buffer_targets(expenses)
            cash_need, taxable_need = calculate_buffer_ramp_up(
                year, start_year, cash_target, taxable_target,
                balances.cash, balances.taxable
            )
            
            logger.debug(f"Cash target: ${cash_target:,.2f} (need ${cash_need:,.2f}), "
                        f"Taxable target: ${taxable_target:,.2f} (need ${taxable_need:,.2f})")
            
            return cash_need, taxable_need
        except Exception as e:
            logger.warning(f"Could not calculate buffer needs: {e}")
            return 0.0, 0.0
    
    def _estimate_conversion_amount(
        self,
        max_conversion_rate: float,
        std_deduction: float,
        year: int
    ) -> float:
        """Estimate conservative conversion amount for preliminary calculations."""
        try:
            from load_data import get_income_tax_brackets
            from calculations import getUpperIncomeRate
            
            tax_brackets = get_income_tax_brackets(year)
            target_bracket_upper = float(getUpperIncomeRate(max_conversion_rate, tax_brackets))
            return max(0, (target_bracket_upper - std_deduction) * 0.5)
        except Exception as e:
            logger.warning(f"Could not estimate conversion amount: {e}")
            return 0.0
    
    def _calculate_ss_taxation(
        self,
        ss_benefits: float,
        agi_without_ss: float,
        filing_status: str
    ) -> float:
        """Calculate taxable portion of Social Security benefits."""
        try:
            from strategy import calculate_ss_taxable_amount
            return calculate_ss_taxable_amount(
                ss_benefits=ss_benefits,
                agi_without_ss=agi_without_ss,
                filing_status=filing_status
            )
        except Exception as e:
            logger.warning(f"Could not calculate SS taxation: {e}")
            return ss_benefits * TAXABLE_SS_RATE  # Fallback to 85%
    
    def _calculate_preliminary_tax(
        self,
        taxable_ss: float,
        ltcg: float,
        conversion: float,
        std_deduction: float,
        year: int,
        filing_status: str
    ) -> float:
        """Calculate preliminary tax estimate."""
        try:
            from load_data import get_income_tax_brackets, get_cap_gains_brackets
            from calculations import calculate_taxable_income, calculate_cap_gains
            import pandas as pd
            
            tax_brackets = get_income_tax_brackets(year)
            cg_brackets = pd.DataFrame(get_cap_gains_brackets(year))
            
            preliminary_income = taxable_ss + ltcg + conversion
            # Clamp to zero: SS + LTCG + conversion can be less than the standard
            # deduction (especially in early SS years or when there is no conversion).
            # calculate_taxable_income treats negative income as a warning; clamping
            # here is the correct economic interpretation (zero tax owed).
            preliminary_taxable_income = max(0.0, preliminary_income - std_deduction)
            ordinary_income = max(0.0, preliminary_taxable_income - ltcg)

            result = calculate_taxable_income(preliminary_taxable_income, tax_brackets)
            federal_tax = result.total_tax
            cg_tax = calculate_cap_gains(ordinary_income, cg_brackets, ltcg)
            
            return federal_tax + cg_tax
        except Exception as e:
            logger.warning(f"Could not calculate preliminary tax: {e}")
            return 0.0
    
    def _calculate_aca_premium(self, year: int, age_primary: int, age_spouse: int) -> float:
        """
        Calculate ACA premium for people under Medicare age (65) with ACA Marketplace coverage.
        
        In Stage 5, people may be collecting Social Security but not yet on Medicare.
        Only calculate ACA premiums if their retirement_coverage_type is "ACA Marketplace".
        If they have "Employer Retiree" coverage, use that premium instead.
        """
        try:
            from config import get_config_manager
            config_mgr = get_config_manager()
            
            total_premium = 0.0
            medicare_age = 65
            
            # Person 1 healthcare (if under 65 and retired)
            if age_primary < medicare_age:
                coverage_type = config_mgr.get("healthcare", "person1_retirement_coverage_type", "None")
                
                if coverage_type == "ACA Marketplace":
                    monthly_premium = float(config_mgr.get("healthcare", "person1_aca_insurance_monthly", 1000))
                    total_premium += monthly_premium * 12
                    logger.debug(f"Person 1 ACA Marketplace (age {age_primary}): ${monthly_premium * 12:,.2f}/year")
                elif coverage_type == "Employer Retiree":
                    # Use employer retiree premium (typically lower than ACA)
                    monthly_premium = float(config_mgr.get("healthcare", "person1_aca_insurance_monthly", 1000))
                    total_premium += monthly_premium * 12
                    logger.debug(f"Person 1 Employer Retiree coverage (age {age_primary}): ${monthly_premium * 12:,.2f}/year")
            
            # Person 2 healthcare (if under 65 and retired)
            if age_spouse > 0 and age_spouse < medicare_age:
                coverage_type = config_mgr.get("healthcare", "person2_retirement_coverage_type", "None")
                
                if coverage_type == "ACA Marketplace":
                    monthly_premium = float(config_mgr.get("healthcare", "person2_aca_insurance_monthly", 1000))
                    total_premium += monthly_premium * 12
                    logger.debug(f"Person 2 ACA Marketplace (age {age_spouse}): ${monthly_premium * 12:,.2f}/year")
                elif coverage_type == "Employer Retiree":
                    # Use employer retiree premium
                    monthly_premium = float(config_mgr.get("healthcare", "person2_aca_insurance_monthly", 1000))
                    total_premium += monthly_premium * 12
                    logger.debug(f"Person 2 Employer Retiree coverage (age {age_spouse}): ${monthly_premium * 12:,.2f}/year")
            
            if total_premium > 0:
                logger.info(f"Year {year}: Retirement healthcare premiums for pre-Medicare individuals: ${total_premium:,.2f}")
            
            return total_premium
            
        except Exception as e:
            logger.warning(f"Could not calculate retirement healthcare premium: {e}")
            return 0.0
    
    def _calculate_anticipated_buffer_needs(
        self,
        balances: PortfolioBalances,
        expenses: float,
        age_primary: int,
        federal_tax: float,
        irmaa_penalty: float,
        aca_premium: float,
        brokerage_account: Any
    ) -> Dict[str, float]:
        """Calculate anticipated buffer needs before conversion optimization."""
        try:
            from strategy import calculate_anticipated_buffer_needs
            
            return calculate_anticipated_buffer_needs(
                balances=balances,
                expenses=expenses,
                age_primary=age_primary,
                federal_tax=federal_tax,
                irmaa_penalty=irmaa_penalty,
                aca_premium=aca_premium,
                medical_costs=0.0,
                brokerage_account=brokerage_account
            )
        except Exception as e:
            logger.warning(f"Could not calculate anticipated buffer needs: {e}")
            return {
                'traditional_to_cash': 0.0,
                'traditional_to_brokerage': 0.0
            }
    
    def _check_aca_subsidy_constraints(
        self,
        age_primary: int,
        age_spouse: int,
        current_income: float,
        std_deduction: float
    ) -> Dict[str, Any]:
        """Check ACA subsidy constraints if applicable."""
        person_under_medicare = (age_primary < MEDICARE_AGE or age_spouse < MEDICARE_AGE)
        
        if not person_under_medicare:
            return {
                'applicable': False,
                'threshold': float('inf'),
                'headroom': float('inf'),
                'preserved': False
            }
        
        # Federal Poverty Level for 2-person household (approximate)
        fpl_2026 = 20440 + 7320  # Base + 1 additional person
        aca_subsidy_threshold = fpl_2026 * 4.0  # 400% FPL threshold (~$111,040)
        
        projected_magi = current_income + std_deduction
        aca_headroom = max(0, aca_subsidy_threshold - projected_magi)
        
        logger.debug(f"ACA subsidy threshold (400% FPL): ${aca_subsidy_threshold:,.0f}, headroom: ${aca_headroom:,.0f}")
        
        return {
            'applicable': True,
            'threshold': aca_subsidy_threshold,
            'headroom': aca_headroom,
            'preserved': False  # Will be updated if conversion is limited
        }
    
    def _calculate_irmaa_headroom(
        self,
        prior_magi: float,
        current_income: float,
        std_deduction: float,
        year: int
    ) -> float:
        """Calculate IRMAA headroom to next bracket."""
        try:
            from load_data import get_medicare_costs
            import pandas as pd
            
            irmaa_brackets = get_medicare_costs(year)
            next_irmaa_threshold = float('inf')
            
            for _, row in irmaa_brackets.iterrows():
                if row['lower'] <= prior_magi <= row['upper']:
                    next_brackets = pd.DataFrame(irmaa_brackets[irmaa_brackets['lower'] >= row['upper']])
                    if not next_brackets.empty:
                        next_irmaa_threshold = float(next_brackets.iloc[0]['lower'])
                    break
            
            return next_irmaa_threshold - current_income - std_deduction
        except Exception as e:
            logger.warning(f"Could not calculate IRMAA headroom: {e}")
            return float('inf')
    
    def _calculate_optimal_roth_conversion(
        self,
        available_for_conversion: float,
        current_income: float,
        max_conversion_rate: float,
        irmaa_headroom: float,
        aca_info: Dict[str, Any],
        balances: PortfolioBalances,
        age_primary: int,
        year: int,
        growth_rate: float,
        std_deduction: float,
        filing_status: str
    ) -> Tuple[float, float]:
        """Calculate optimal Roth conversion using BETR with constraints."""
        roth_conversion = 0.0
        optimal_amount = 0.0

        try:
            from betr_roth_conversion import optimize_conversion_amount, BETRInputs, calculate_betr
            from calculations import get_stage_specific_conversion_rate

            config_rate = get_stage_specific_conversion_rate(self.name)
            stage_max_conversion_rate = max_conversion_rate if max_conversion_rate > 0 else config_rate

            # When 60-day rollover is ON, cash above the safety reserve supplements
            # brokerage as the source for the conversion tax — same logic as Stage 3/4.
            _eff_taxable_s5 = self._effective_taxable_for_conversion(
                brokerage_balance=balances.taxable,
                cash_balance=balances.cash,
                safety_reserve=self._get_safety_reserve(),
            )

            # Use BETR algorithm
            optimal_amount, betr_results = optimize_conversion_amount(
                traditional_ira_balance=available_for_conversion,
                current_agi=current_income,
                target_tax_bracket=stage_max_conversion_rate,
                year=year,
                pay_from_taxable=True,
                taxable_account_balance=_eff_taxable_s5,
                years_to_withdrawal=(get_rmd_age(year - age_primary) - age_primary) if age_primary > 0 else 10,
                annual_return=growth_rate - 1.0
            )
            
            if optimal_amount <= 0:
                logger.info('No conversion: insufficient tax bracket room with SS income')
                return 0.0, 0.0
            
            # Apply constraints
            max_safe_conversion = optimal_amount
            limiting_factor = "tax_bracket"
            
            # Check ACA subsidy impact (highest priority)
            if aca_info['applicable'] and aca_info['headroom'] < max_safe_conversion:
                max_safe_conversion = max(0, aca_info['headroom'])
                limiting_factor = "aca_subsidy"
                aca_info['preserved'] = True
                logger.info(f"ACA subsidy constraint: limiting conversion to ${max_safe_conversion:,.0f}")
            
            # Check IRMAA impact (second priority)
            if irmaa_headroom < max_safe_conversion:
                max_safe_conversion = max(0, irmaa_headroom)
                limiting_factor = "irmaa" if limiting_factor == "tax_bracket" else f"{limiting_factor}+irmaa"
                logger.info(f"IRMAA constraint: limiting conversion to ${max_safe_conversion:,.0f}")
            
            # Verify reduced amount is still beneficial
            if max_safe_conversion > 0 and max_safe_conversion < optimal_amount:
                reduced_inputs = BETRInputs(
                    current_marginal_rate=stage_max_conversion_rate,
                    expected_future_rate=0.24,
                    conversion_amount=max_safe_conversion,
                    traditional_ira_balance=balances.traditional,
                    pay_from_taxable=True,
                    taxable_account_balance=_eff_taxable_s5,
                    years_to_withdrawal=(get_rmd_age(year - age_primary) - age_primary) if age_primary > 0 else 10,
                    annual_return=growth_rate - 1.0
                )
                reduced_results = calculate_betr(reduced_inputs)
                
                if reduced_results.conversion_recommended:
                    roth_conversion = max_safe_conversion
                    logger.info(f"BETR: {reduced_results.betr:.2%}, Converting ${max_safe_conversion:,.0f} ({limiting_factor}-limited)")
                else:
                    logger.info(f"BETR: {reduced_results.betr:.2%}, Conversion not recommended at {limiting_factor}-limited amount")
            elif max_safe_conversion <= 0:
                logger.info(f"No conversion room due to SS income and {limiting_factor} constraint")
            else:
                if betr_results.conversion_recommended:
                    roth_conversion = optimal_amount
                    logger.info(f"BETR: {betr_results.betr:.2%}, Converting ${optimal_amount:,.0f} with SS income")
                else:
                    logger.info(f"BETR: {betr_results.betr:.2%}, Conversion not recommended despite SS income")
        
        except Exception as e:
            logger.warning(f"BETR calculation failed: {e}, falling back to conservative method")
            # Fallback to conservative method
            try:
                from load_data import get_income_tax_brackets
                from calculations import get_target_conversion_bracket, getUpperIncomeRate
                import pandas as pd
                
                tax_brackets = get_income_tax_brackets(year)
                try:
                    target_bracket_rate, target_bracket_upper = get_target_conversion_bracket(
                        max_conversion_rate, pd.DataFrame(tax_brackets)
                    )
                except ValueError:
                    target_bracket_upper = float(getUpperIncomeRate(0.22, tax_brackets))
                
                tax_headroom = target_bracket_upper - std_deduction - current_income
                conversion_room = min(irmaa_headroom, tax_headroom)
                if aca_info['applicable']:
                    conversion_room = min(conversion_room, aca_info['headroom'])
                roth_conversion = min(conversion_room * 0.8, available_for_conversion)
            except Exception as e2:
                logger.warning(f"Fallback conversion calculation failed: {e2}")
        
        return roth_conversion, optimal_amount
    
    def _calculate_daf_contribution(
        self,
        age_primary: int,
        age_spouse: int,
        std_deduction: float,
        agi: float,
        year: int,
        filing_status: str,
        taxable_balance: float
    ) -> Tuple[float, float]:
        """Calculate DAF contribution for tax optimization."""
        try:
            from strategy import _calculate_daf_for_year
            from config import get_config_manager
            from strategy import calculate_state_tax
            
            config_mgr = get_config_manager()
            
            # Get property tax
            try:
                property_tax = float(config_mgr.get("expenses", "living_expenses", {}).get("property_tax", 0))
            except Exception:
                property_tax = 0.0
            
            # Calculate state tax
            state_tax, _ = calculate_state_tax(
                state_agi=agi,
                year=year,
                filing_status=filing_status,
                retirement_income=0,
                ss_benefits=0
            )
            
            return _calculate_daf_for_year(
                age_primary, age_spouse, std_deduction, state_tax, property_tax, taxable_balance,
                year=year
            )
        except Exception as e:
            logger.warning(f"Could not calculate DAF contribution: {e}")
            return 0.0, 0.0
    
    def _calculate_daf_enhanced_conversion(
        self,
        daf_contribution: float,
        daf_tax_excess: float,
        roth_conversion: float,
        available_for_conversion: float,
        irmaa_headroom: float,
        aca_info: Dict[str, Any],
        current_income: float,
        max_conversion_rate: float,
        std_deduction: float,
        year: int
    ) -> float:
        """Calculate DAF-enhanced Roth conversion."""
        if daf_contribution <= 0 or daf_tax_excess <= 0 or roth_conversion <= 0:
            return 0.0
        
        try:
            from load_data import get_income_tax_brackets
            from calculations import getUpperIncomeRate
            
            # Calculate how much additional conversion we can do
            max_additional = daf_tax_excess
            
            # Respect available Traditional balance
            max_additional = min(max_additional, available_for_conversion - roth_conversion)
            
            # Respect IRMAA headroom
            if irmaa_headroom < float('inf'):
                max_additional = min(max_additional, irmaa_headroom - roth_conversion)
            
            # Respect ACA subsidy threshold
            if aca_info['applicable'] and aca_info['headroom'] < float('inf'):
                max_additional = min(max_additional, aca_info['headroom'] - roth_conversion)
            
            # Ensure total conversion doesn't exceed max_conversion_rate bracket
            tax_brackets = get_income_tax_brackets(year)
            target_bracket_upper = float(getUpperIncomeRate(max_conversion_rate, tax_brackets))
            total_income_with_enhancement = current_income + roth_conversion + max_additional
            projected_agi = total_income_with_enhancement - std_deduction
            
            if projected_agi > target_bracket_upper:
                room_in_bracket = max(0, target_bracket_upper - (current_income + roth_conversion - std_deduction))
                max_additional = min(max_additional, room_in_bracket)
                logger.debug(f"DAF optimization capped to stay within {max_conversion_rate:.0%} bracket")
            
            return max(0, max_additional)
        except Exception as e:
            logger.warning(f"Could not calculate DAF-enhanced conversion: {e}")
            return 0.0
    
    def _plan_january_bracket_fill_withdrawal(
        self,
        year: int,
        pnc_savings_balance: float,
        annual_expenses: float,
        aca_premium: float,
        age_primary: int,
        age_spouse: int,
        filing_status: str
    ) -> Optional[dict]:
        """
        Use January Bracket-Fill Strategy if enabled in configuration.
        
        This is an OPTIONAL path that can complement or replace the existing BETR logic.
        Returns withdrawal plan if enabled; None otherwise.
        
        Args:
            year: Current year
            pnc_savings_balance: PNC Savings account balance (actual spendable cash)
            annual_expenses: Annual living expenses
            aca_premium: ACA insurance premium
            age_primary: Primary person's age
            age_spouse: Spouse's age
            filing_status: Tax filing status
        
        Returns:
            JanuaryWithdrawalPlan dict or None if not enabled
        """
        # Check if January Bracket-Fill is enabled in config
        try:
            from config import get_config_value
            use_january_strategy = get_config_value(
                'tax_strategy', 
                'use_january_bracket_fill_strategy', 
                False
            )
        except:
            use_january_strategy = False
        
        if not use_january_strategy:
            logger.debug("Stage 5: January Bracket-Fill Strategy not enabled in config")
            return None
        
        # Get bracket parameters for this year
        try:
            import csv
            bracket_12_upper = None
            std_deduction_value = None
            
            # Read bracket from income_rates.csv
            from settings import data_path as _data_path
            _csv_path = str(_data_path('income_rates.csv'))
            with open(_csv_path) as f:
                for row in csv.DictReader(f):
                    if (int(row['year']) == year and 
                        row['filing_status'] == filing_status and 
                        abs(float(row['rate']) - 0.12) < 0.001):
                        bracket_12_upper = float(row['upper'])
                        break
            
            # Get standard deduction
            std_deduction_value = self.tax_calculator.calculate_standard_deduction(
                filing_status, year, age_primary, age_spouse
            )
        except Exception as e:
            logger.warning(f"Stage 5: Could not read bracket data: {e}")
            return None
        
        if not bracket_12_upper or not std_deduction_value:
            logger.warning("Stage 5: Missing bracket or deduction data for January strategy")
            return None
        
        # Read safety reserve from config (default = 5 months of expenses)
        try:
            from config import get_config_value
            _safety_reserve = float(get_config_value(
                'tax_strategy', 'savings_safety_reserve',
                round(annual_expenses / 12 * 5)
            ))
        except:
            _safety_reserve = round(annual_expenses / 12 * 5)
        
        # Initialize January strategy
        strategy = JanuaryBracketFillStrategy(
            annual_expenses=annual_expenses,
            savings_account_safety_reserve=_safety_reserve,
            bracket_12_upper=bracket_12_upper,
            standard_deduction=std_deduction_value
        )
        
        # Plan the withdrawal
        try:
            # Withholding rate = stage 5 max conversion rate (from config) ÷ 100
            try:
                from config import get_config_value
                _stage_rate_pct = float(get_config_value(
                    'tax_strategy', 'stage_5_max_conversion_rate', 12
                ))
            except:
                _stage_rate_pct = 12.0
            _withholding_rate = _stage_rate_pct / 100.0
            
            plan = strategy.plan_january_withdrawal(
                    pnc_savings_balance_jan1=pnc_savings_balance,
                    estimated_tax_rate=_withholding_rate,
                    aca_premium=aca_premium,
                    conversion_date=datetime(year, 1, 15),
                    year=year,
                    filing_status=filing_status,
                    age_primary=age_primary,
                    age_spouse=age_spouse,
                    tax_calculator=self.tax_calculator
                )
            
            logger.info(
                f"Stage 5: January Bracket-Fill plan generated: "
                f"Shortfall=${plan.pnc_shortfall:,.0f}, "
                f"Traditional withdrawal=${plan.total_traditional_withdrawal:,.0f}, "
                f"Roth conversion=${plan.roth_conversion_amount:,.0f}"
            )
            
            return {
                'plan': plan,
                'pnc_shortfall': plan.pnc_shortfall,
                'traditional_withdrawal': plan.total_traditional_withdrawal,
                'roth_conversion': plan.roth_conversion_amount,
                'conversion_withholding': plan.conversion_withholding,
                'redeposit_deadline': plan.sixty_day_redeposit_deadline,
            }
        except Exception as e:
            logger.warning(f"Stage 5: January Bracket-Fill planning failed: {e}")
            return None
    
    def _execute_rebalancing(
        self,
        balances: PortfolioBalances,
        expenses: float,
        roth_conversion: float,
        year: int,
        age_primary: int,
        total_tax: float,
        irmaa_penalty: float,
        aca_premium: float,
        brokerage_account: Any
    ) -> Tuple[PortfolioBalances, Dict[str, float]]:
        """Execute account rebalancing."""
        try:
            from strategy import rebalance_accounts
            
            new_balances, transactions, rebal_dl = rebalance_accounts(
                balances=balances,
                expenses=expenses,
                roth_conversion=roth_conversion,
                year=year,
                age_primary=age_primary,
                stage=self.name,
                federal_tax=total_tax,
                irmaa_penalty=irmaa_penalty,
                aca_premium=aca_premium,
                medical_costs=0.0,
                brokerage_account=brokerage_account,
            )
            
            return new_balances, transactions
        except Exception as e:
            logger.warning(f"Could not execute rebalancing: {e}")
            return balances, {
                'cash_replenishment': 0.0,
                'brokerage_replenishment': 0.0,
                'traditional_to_cash': 0.0,
                'traditional_to_brokerage': 0.0,
                'brokerage_to_cash': 0.0,
                'roth_to_cash': 0.0,
                'roth_to_brokerage': 0.0,
                'conversion_executed': 0.0,
                'brokerage_ltcg': 0.0
            }
    
    def _ensure_standard_deduction_target(
        self,
        strategy: 'YearlyStrategy',
        balances: PortfolioBalances,
        transactions: Dict[str, float],
        taxable_ss: float,
        roth_conversion: float,
        min_ordinary_income_target: float,
        std_deduction: float,
        year: int
    ) -> Tuple[PortfolioBalances, Dict[str, float]]:
        """Ensure 90% standard deduction target is met with ordinary income."""
        trad_withdrawal_so_far = transactions['traditional_to_cash'] + transactions['traditional_to_brokerage']
        ordinary_income_so_far = taxable_ss + roth_conversion + trad_withdrawal_so_far

        if ordinary_income_so_far < min_ordinary_income_target and balances.traditional > 0:
            additional_needed = min_ordinary_income_target - ordinary_income_so_far
            additional_withdrawal = min(additional_needed, balances.traditional)

            balances = PortfolioBalances(
                cash=balances.cash + additional_withdrawal,
                taxable=balances.taxable,
                traditional=balances.traditional - additional_withdrawal,
                roth=balances.roth,
                daf=balances.daf
            )
            transactions['traditional_to_cash'] += additional_withdrawal

            logger.info(
                f"Year {year}: Added ${additional_withdrawal:,.0f} Traditional withdrawal "
                f"to reach 90% std deduction target (${min_ordinary_income_target:,.0f})"
            )

            self._log_decision(
                strategy, 'tax_strategy', 'Standard Deduction Optimization (0% Tax)',
                f'Added ${additional_withdrawal:,.0f} Traditional withdrawal',
                f'Roth conversion + SS income ({ordinary_income_so_far - additional_withdrawal:,.0f}) '
                f'+ ${additional_withdrawal:,.0f} withdrawal = 90% of standard deduction '
                f'(${min_ordinary_income_target:,.0f}), resulting in ~0% marginal tax on these dollars.',
                std_deduction=std_deduction,
                target_income=min_ordinary_income_target,
                additional_withdrawal=additional_withdrawal
            )
        elif ordinary_income_so_far >= min_ordinary_income_target:
            logger.info(f"Year {year}: Ordinary income ${ordinary_income_so_far:,.0f} already meets target")

            _target_ratio = ordinary_income_so_far / min_ordinary_income_target if min_ordinary_income_target > 0 else 999
            if _target_ratio <= 2.0:
                self._log_decision(
                    strategy, 'tax_strategy', 'Standard Deduction Optimization (0% Tax)',
                    'Target met via SS income + Roth conversion + buffer withdrawals',
                    f'Ordinary income of ${ordinary_income_so_far:,.0f} meets the 90% standard deduction '
                    f'target (${min_ordinary_income_target:,.0f}). The standard deduction '
                    f'(${std_deduction:,.0f}) offsets the first ${std_deduction:,.0f} of income, '
                    f'keeping the marginal rate on the last dollars at ~0%.',
                    std_deduction=std_deduction,
                    target_income=min_ordinary_income_target
                )

        return balances, transactions
    
    def _calculate_taxes(
        self,
        agi: float,
        deduction: float,
        ltcg: float,
        year: int,
        filing_status: str
    ) -> Tuple[float, float]:
        """Calculate federal and capital gains taxes."""
        try:
            from load_data import get_income_tax_brackets, get_cap_gains_brackets
            from calculations import calculate_taxable_income, calculate_cap_gains
            import pandas as pd
            
            tax_brackets = get_income_tax_brackets(year)
            cg_brackets = pd.DataFrame(get_cap_gains_brackets(year))
            
            taxable_income = agi - deduction
            # Ordinary income = taxable income minus LTCG (which is taxed at
            # preferential rates).  Pass only ordinary income to the progressive
            # brackets so LTCG is not double-taxed at both ordinary and CG rates.
            ordinary_income = max(0.0, taxable_income - ltcg)
            result = calculate_taxable_income(ordinary_income, tax_brackets)
            federal_tax = result.total_tax
            
            cg_tax = calculate_cap_gains(ordinary_income, cg_brackets, ltcg)
            
            return federal_tax, cg_tax
        except Exception as e:
            logger.warning(f"Could not calculate taxes: {e}")
            return 0.0, 0.0
    
    def _calculate_state_tax(
        self,
        agi: float,
        year: int,
        filing_status: str,
        trad_withdrawal: float,
        roth_conversion: float,
        taxable_ss: float,
        state: Optional[str] = None
    ) -> float:
        """Calculate state income tax using configured state."""
        try:
            from strategy import calculate_state_tax
            
            state_tax, _ = calculate_state_tax(
                state_agi=agi,
                state=state,  # None → reads retirement_state from config
                year=year,
                filing_status=filing_status,
                retirement_income=trad_withdrawal + roth_conversion,
                ss_benefits=taxable_ss
            )
            
            logger.info(f"Year {year}: State tax calculated: ${state_tax:,.2f}")
            return state_tax
        except Exception as e:
            logger.warning(f"Could not calculate state tax: {e}")
            return 0.0
    
    # ==================== Decision Logging ====================
    
    def _log_ss_income(self, strategy: YearlyStrategy, ss_benefits: float, taxable_ss: float) -> None:
        """Log Social Security income decision."""
        ss_tax_pct = (taxable_ss / ss_benefits * 100) if ss_benefits > 0 else 0
        self._log_decision(
            strategy, 'ss_decisions', 'Social Security Income',
            f'${ss_benefits:,.0f}/yr (${taxable_ss:,.0f} taxable = {ss_tax_pct:.1f}%)',
            f'Social Security taxation uses IRS formula based on combined income. At this income level, {ss_tax_pct:.1f}% of SS benefits are taxable.',
            ss_benefits=ss_benefits,
            taxable_ss=taxable_ss,
            taxable_ss_pct=ss_tax_pct
        )
    
    def _log_irmaa_assessment(
        self,
        strategy: YearlyStrategy,
        irmaa_penalty: float,
        prior_magi: float,
        age_primary: int,
        age_spouse: int,
        irmaa_headroom: float,
        year: int
    ) -> None:
        """Log IRMAA assessment decision."""
        people_on_medicare = sum([age_primary >= MEDICARE_AGE, age_spouse >= MEDICARE_AGE])
        self._log_decision(
            strategy, 'irmaa_decisions', 'IRMAA Assessment',
            f'${irmaa_penalty:,.0f} penalty ({people_on_medicare} person(s) on Medicare)',
            'IRMAA is based on MAGI from 2 years prior. Roth conversions are capped at IRMAA headroom.',
            prior_magi=prior_magi,
            people_on_medicare=people_on_medicare,
            irmaa_headroom=irmaa_headroom
        )
    
    def _log_roth_conversion_decision(
        self,
        strategy: YearlyStrategy,
        roth_conversion: float,
        optimal_amount: float,
        age_primary: int,
        age_spouse: int,
        aca_info: Dict[str, Any],
        balances: PortfolioBalances,
        year: int = 0
    ) -> None:
        """Log Roth conversion decision."""
        older_age = max(age_primary, age_spouse)
        birth_year_primary = year - age_primary if year and age_primary else 1960
        birth_year_spouse = year - age_spouse if year and age_spouse else 1960
        rmd_age = get_rmd_age(max(birth_year_primary, birth_year_spouse))
        years_to_rmd = max(0, rmd_age - older_age)
        
        if roth_conversion > 0 and roth_conversion < optimal_amount:
            constraint_reason = "IRMAA"
            if aca_info['applicable'] and aca_info['preserved']:
                constraint_reason = "ACA subsidy preservation"
            
            self._log_decision(
                strategy, 'roth_conversion', 'Roth Conversion',
                f'Convert ${roth_conversion:,.0f} ({constraint_reason}-limited)',
                f'BETR recommended ${optimal_amount:,.0f} but limited by {constraint_reason}. {years_to_rmd} years until RMDs.',
                roth_conversion=roth_conversion,
                optimal_amount=optimal_amount,
                years_to_rmd=years_to_rmd
            )
        elif roth_conversion > 0:
            self._log_decision(
                strategy, 'roth_conversion', 'Roth Conversion',
                f'Convert ${roth_conversion:,.0f} (with SS income)',
                f'BETR recommended this conversion. Fits within all constraints. {years_to_rmd} years until RMDs.',
                roth_conversion=roth_conversion,
                years_to_rmd=years_to_rmd
            )
        else:
            self._log_decision(
                strategy, 'roth_conversion', 'Roth Conversion',
                'No conversion',
                f'BETR did not recommend conversion, or SS income plus constraints left no room. {years_to_rmd} years until RMDs.',
                years_to_rmd=years_to_rmd
            )
    
    def _log_daf_conversion_enhancement(
        self,
        strategy: YearlyStrategy,
        daf_contribution: float,
        daf_tax_excess: float,
        daf_enhanced_conversion: float,
        total_roth_conversion: float,
        irmaa_headroom: float,
        aca_info: Dict[str, Any]
    ) -> None:
        """Log DAF conversion enhancement decision."""
        constraint_note = ""
        if aca_info['applicable'] and aca_info['headroom'] < float('inf'):
            constraint_note = " while preserving ACA subsidies"
        elif irmaa_headroom < float('inf'):
            constraint_note = " while staying within IRMAA constraints"
        
        self._log_decision(
            strategy, 'tax_strategy', 'DAF Conversion Optimization',
            f'Increased Roth conversion by ${daf_enhanced_conversion:,.0f}',
            f'DAF contribution (${daf_contribution:,.0f}) creates ${daf_tax_excess:,.0f} of additional deduction. '
            f'This allows ${daf_enhanced_conversion:,.0f} more Roth conversion at same effective tax rate{constraint_note}.',
            daf_contribution=daf_contribution,
            daf_tax_excess=daf_tax_excess,
            additional_conversion=daf_enhanced_conversion,
            total_conversion=total_roth_conversion
        )
