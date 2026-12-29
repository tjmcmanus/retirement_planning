"""
Stage 2: Prep for Retirement

Refactored implementation using BaseLifeStageStrategy with dependency injection.
Within 10 years of retirement - optimize contribution types and account balances.
"""

import logging
from typing import Any, Optional

from salt_cap import salt_cap_for

from ..base_strategy import BaseLifeStageStrategy
from ..interfaces import ITaxCalculator, IAccountManager
from ..models import PortfolioBalances, YearlyStrategy

logger = logging.getLogger(__name__)

# Fallback constants — used only when ira_limits.csv has no row for the year
_ROTH_IRA_INCOME_LIMIT_FALLBACK = 240_000  # MFJ phase-out upper bound
_IRA_CONTRIBUTION_LIMIT_FALLBACK = 7_000   # base limit (age < 50)


class Stage2PrepForRetirement(BaseLifeStageStrategy):
    """
    Stage 2: Prep for Retirement (within 10 years of planned retirement)
    
    - Still employed with wages
    - Focus: balance Roth, Traditional, and Taxable account ratios
    - Evaluate Roth 401k vs Traditional 401k based on tax rates
    - Backdoor Roth: contribute to Traditional IRA then convert (if income too high)
    - Mega backdoor Roth via employer 401k after-tax contributions
    - If Traditional accounts are too large, redirect savings to taxable brokerage
    - Healthcare costs still covered by employer
    """
    
    PREP_WINDOW_YEARS = 10  # Years before retirement that this stage activates
    
    def __init__(
        self,
        tax_calculator: Optional[ITaxCalculator] = None,
        account_manager: Optional[IAccountManager] = None
    ):
        """
        Initialize Stage 2 Prep for Retirement strategy.
        
        Args:
            tax_calculator: Tax calculator for tax computations
            account_manager: Account manager for withdrawals/conversions
        """
        super().__init__(
            name="Stage 2: Prep for Retirement",
            description="Within 10 years of retirement — balance Roth/Traditional/Taxable, optimize contribution type",
            tax_calculator=tax_calculator,
            account_manager=account_manager
        )
        # DAF carryforward persists across years (IRC §170 — up to 5-year carryforward).
        # Initialised to 0 at the start of each full simulation run; the engine creates
        # a new Stage2 instance per run so this resets correctly.
        self._daf_carryforward: float = 0.0
    
    def applies(
        self,
        age_primary: int,
        age_spouse: int,
        year: int,
        has_wages: bool,
        has_ss: bool,
        latest_retirement_year: Optional[int] = None
    ) -> bool:
        """
        Applies when employed AND within PREP_WINDOW_YEARS of the last retirement date.
        
        Anchored to the *latest* retirement year so that Stage 2 covers the
        full prep window up until the last earner retires.
        
        Args:
            age_primary: Primary person's age
            age_spouse: Spouse's age
            year: Current year
            has_wages: Whether there is wage income
            has_ss: Whether Social Security has started
            latest_retirement_year: Override the config lookup (used in tests)
            
        Returns:
            True if this stage applies
        """
        if not has_wages:
            return False
        
        if latest_retirement_year is None:
            try:
                from config import get_config_manager
                config_mgr = get_config_manager()
                
                retirement_year_primary = config_mgr.get("personal_info", "person1_retirement_year", None)
                retirement_year_spouse = config_mgr.get("personal_info", "person2_retirement_year", None)
                
                # If retirement years are not configured, not in prep window
                if retirement_year_primary is None and retirement_year_spouse is None:
                    return False
                
                latest_retirement_year = max(
                    retirement_year_primary if retirement_year_primary is not None else year,
                    retirement_year_spouse if retirement_year_spouse is not None else year
                )
            except Exception:
                return False

        years_to_retirement = latest_retirement_year - year

        # Include the retirement year itself (years_to_retirement == 0):
        # the person works a partial year and contributions/taxes still apply.
        return 0 <= years_to_retirement <= self.PREP_WINDOW_YEARS
    
    def calculate_strategy(
        self,
        year: int,
        balances: PortfolioBalances,
        expenses: float,
        **kwargs: Any
    ) -> YearlyStrategy:
        """
        Calculate pre-retirement optimization strategy.
        
        Key decisions made each year:
        1. Assess whether Roth 401k or Traditional 401k is more tax-efficient
        2. If Traditional balance is large relative to Roth, redirect to Roth 401k
        3. If income too high for direct Roth IRA, execute backdoor Roth
        4. If Traditional balance is very large, invest in taxable brokerage
        5. Use BETR to validate any Roth conversion is beneficial
        
        Args:
            year: Current year
            balances: Current portfolio balances
            expenses: Annual expenses
            **kwargs: Additional parameters including:
                - wages: Annual wages/salary
                - age_primary: Primary person's age
                - age_spouse: Spouse's age
                - ss_benefits: Social Security benefits (if any)
                - max_conversion_rate: Maximum tax rate for conversions
                
        Returns:
            YearlyStrategy with all calculations
        """
        # Validate dependencies
        self._validate_dependencies()

        # Extract parameters
        wages = kwargs.get('wages', 0.0)
        age_primary = kwargs.get('age_primary', 0)
        age_spouse = kwargs.get('age_spouse', 0)
        ss_benefits = kwargs.get('ss_benefits', 0.0)
        max_conversion_rate = kwargs.get('max_conversion_rate', 0.24)
        filing_status = kwargs.get('filing_status', 'married_filing_jointly')
        state = kwargs.get('state', 'PA')
        # Engine passes the global carryforward via kwarg; fall back to the
        # instance var so the stage still works when called standalone.
        _engine_carryforward = kwargs.get('daf_carryforward_prior', None)
        if _engine_carryforward is not None:
            self._daf_carryforward = float(_engine_carryforward)

        logger.info(
            f"Stage 2 [1/8] start — year={year}, age={age_primary}/{age_spouse}, "
            f"wages=${wages:,.0f}"
        )
        
        # Log if SS benefits present (age-gap marriage scenario)
        if ss_benefits > 0:
            logger.info(
                f"Stage 2 Prep: SS Benefits=${ss_benefits:,.2f} "
                "(one spouse collecting while other still working)"
            )
        
        # Create base strategy object
        strategy = self._create_yearly_strategy(
            year, age_primary, age_spouse, balances
        )
        
        # Set wages and SS benefits
        strategy.wages = wages
        strategy.ss_benefits = ss_benefits
        
        # Calculate full healthcare costs (premiums + OOP).
        # _calculate_preretirement_healthcare covers insured premiums only;
        # calculate_total_healthcare_costs adds age-adjusted out-of-pocket costs
        # (dental, vision, hearing, co-pays) on top of those premiums.
        # IRMAA/Medicare will return $0 for under-65 persons, so passing prior_magi=0
        # is safe here.
        try:
            from strategy import calculate_total_healthcare_costs, get_health_status_from_config
            _health_status = get_health_status_from_config()
            healthcare_total, _hc_breakdown = calculate_total_healthcare_costs(
                age_primary=age_primary,
                age_spouse=age_spouse,
                magi_two_years_ago=0.0,  # No IRMAA pre-Medicare
                year=year,
                filing_status=filing_status,
                health_status=_health_status,
                has_medigap=False  # Not on Medicare yet
            )
            logger.info(f"Stage 2: Total healthcare costs=${healthcare_total:,.2f} "
                        f"(premiums + OOP, health_status={_health_status})")
        except Exception as e:
            logger.warning(f"Stage 2: Could not calculate full healthcare costs, falling back: {e}")
            healthcare_total = self._calculate_preretirement_healthcare(
                year, age_primary, age_spouse
            )

        healthcare_costs = healthcare_total
        strategy.healthcare_costs = healthcare_costs
        
        # Get contribution rates from config
        contribution_rates = self._get_contribution_rates()
        contribution_401k = wages * contribution_rates['traditional']
        contribution_roth = wages * contribution_rates['roth']
        
        # Expected retirement rate and employer match settings
        _, match_pct, retirement_rate = self._get_split_settings()
        
        # Employer match on the 401k deferral; always pre-tax, so it is added to
        # the Traditional balance regardless of the Roth/Traditional choice.
        employer_match = wages * min(contribution_rates['traditional'], match_pct)
        
        # Decision 1: Should new 401k contributions go Roth or Traditional?
        prefer_roth_401k, contrib_reason = self._determine_contribution_type(
            wages,
            contribution_401k,
            balances,
            retirement_rate,
            filing_status,
            year
        )
        
        # Calculate AGI based on contribution type
        agi_before_conversion = wages if prefer_roth_401k else wages - contribution_401k
        logger.info(f"Stage 2 [2/8] AGI before conversion=${agi_before_conversion:,.0f}")

        # Standard deduction — needed for conversion sizing and tax computation
        std_deduction = self.tax_calculator.calculate_standard_deduction(
            filing_status, year, age_primary, age_spouse
        )

        # Preliminary tax on wages only (pre-conversion) — used to size the
        # Roth conversion in _calculate_prep_roth_conversion.
        taxable_income_pre = max(0, agi_before_conversion - std_deduction)
        federal_tax_pre, max_rate, upper_bracket = self.tax_calculator.calculate_federal_tax(
            taxable_income_pre, filing_status, year
        )
        logger.info(
            f"Stage 2 [3/8] pre-conversion tax=${federal_tax_pre:,.0f}, "
            f"std_ded=${std_deduction:,.0f}, rate={max_rate:.0%}"
        )

        # Calculate FICA taxes
        fica_tax = self._calculate_fica_tax(wages)

        # Log contribution type decision
        self._log_decision(
            strategy,
            'contribution_decisions',
            '401k Contribution Type',
            'Roth 401k' if prefer_roth_401k else 'Traditional 401k',
            contrib_reason,
            current_rate=max_rate,
            expected_retirement_rate=retirement_rate,
            trad_balance=balances.traditional,
            roth_balance=balances.roth
        )
        
        if employer_match > 0:
            self._log_decision(
                strategy,
                'contribution_decisions',
                'Employer Match',
                f'${employer_match:,.0f} added pre-tax to Traditional',
                'Employer match always goes in pre-tax, regardless of the '
                'Roth/Traditional choice for your own deferral.',
                employer_match=employer_match
            )

        # Decision 2: Backdoor Roth IRA
        backdoor_roth_amount = self._calculate_backdoor_roth(
            strategy,
            agi_before_conversion
        )
        logger.info(f"Stage 2 [4/8] backdoor Roth=${backdoor_roth_amount:,.0f}")

        # Decision 3: BETR-validated Roth conversion.
        logger.info("Stage 2 [5/8] calculating Roth conversion…")
        roth_conversion = self._calculate_prep_roth_conversion(
            strategy,
            balances,
            agi_before_conversion,
            std_deduction,
            max_rate,
            upper_bracket,
            max_conversion_rate,
            age_primary,
            filing_status,
            year
        )

        logger.info(f"Stage 2 [6/8] Roth conversion=${roth_conversion:,.0f}")

        # ── Traditional → Brokerage pre-fund (Direct Indexing seed) ──────────
        # Scheduled distribution this year: moved to Brokerage with a zero-gain lot
        # and added to ordinary income. The Roth conversion is suppressed.
        balances, _prefund_amount = self._apply_trad_prefund(
            strategy, year, age_primary, balances, 0.0, 0.0,
            kwargs.get('brokerage_account'),
        )
        if _prefund_amount > 0:
            roth_conversion = 0.0

        # ── DAF initial / bundle contribution (Stage 2 support) ──────────────
        # Short-circuit immediately when has_daf is False so we never import
        # strategy.py or call get_config_manager() unnecessarily (avoids hangs
        # in tests and keeps the hot path fast).
        daf_contribution  = 0.0
        daf_tax_excess    = 0.0
        daf_deductible    = 0.0   # actual deduction applied this year (new + carryforward, 30%-capped)
        daf_carryforward_new = self._daf_carryforward
        try:
            from config import get_config_manager as _gcm
            _cfg = _gcm()
            _has_daf = bool(_cfg.get("charitable_giving", "has_daf", False))
        except Exception:
            _has_daf = False

        if _has_daf:
            logger.info("Stage 2 [6b/8] DAF enabled — computing contribution…")
            try:
                from strategy import _calculate_daf_for_year
                _property_tax = 0.0
                try:
                    _property_tax = float(_cfg.get("tax_strategy", "property_tax_annual", 0))
                except Exception:
                    pass
                # Use pre-conversion state tax as approximation for SALT
                _state_tax_approx = self.tax_calculator.calculate_state_tax(
                    agi_before_conversion, state, year, filing_status=filing_status
                )
                daf_contribution, _ = _calculate_daf_for_year(
                    age_primary, age_spouse, std_deduction,
                    _state_tax_approx, _property_tax,
                    balances.taxable,
                    year=year,
                    magi=agi_before_conversion + roth_conversion + _prefund_amount,
                )
                logger.info(f"Stage 2 [6b/8] DAF contribution=${daf_contribution:,.0f}")

                # ── IRC §170: 30% AGI limit for appreciated-securities donations ──
                # AGI for the limit uses the full post-conversion income so that a
                # large Roth conversion doesn't artificially shrink the deductible
                # amount.  We know roth_conversion at this point because it was
                # computed in step [5/8] above.
                _agi_for_limit = agi_before_conversion + roth_conversion + _prefund_amount
                _daf_30pct_limit = _agi_for_limit * 0.30
                _available_daf   = daf_contribution + self._daf_carryforward
                _daf_deductible  = min(_available_daf, _daf_30pct_limit)
                daf_deductible   = _daf_deductible   # expose outside try block
                daf_carryforward_new = _available_daf - _daf_deductible

                # daf_tax_excess = amount by which itemised deductions exceed std deduction.
                # SALT (state tax + property tax, capped by the year's MAGI-phased-out cap) is also included.
                _salt = min(salt_cap_for(_agi_for_limit, year, filing_status), _state_tax_approx + _property_tax)
                _total_itemised = _daf_deductible + _salt
                daf_tax_excess  = max(0.0, _total_itemised - std_deduction)

                logger.info(
                    f"Stage 2 [6b/8] DAF 30% limit: AGI=${_agi_for_limit:,.0f}, "
                    f"limit=${_daf_30pct_limit:,.0f}, "
                    f"available (incl. carryforward ${self._daf_carryforward:,.0f})=${_available_daf:,.0f}, "
                    f"deductible=${_daf_deductible:,.0f}, "
                    f"carryforward_new=${daf_carryforward_new:,.0f}, "
                    f"tax_excess=${daf_tax_excess:,.0f}"
                )
            except Exception as _daf_exc:
                logger.warning(f"Stage 2 DAF calculation skipped: {_daf_exc}")

        # Deduct DAF from brokerage if it fires this year
        if daf_contribution > 0:
            balances = PortfolioBalances(
                cash=balances.cash,
                taxable=max(0.0, balances.taxable - daf_contribution),
                traditional=balances.traditional,
                roth=balances.roth,
                daf=balances.daf + daf_contribution,
            )
            logger.info(f"Year {year} Stage 2: DAF contribution ${daf_contribution:,.0f} from Brokerage")

        # ── Persist DAF carryforward for next year (IRC §170 5-year carry-forward) ──
        self._daf_carryforward = daf_carryforward_new
        if self._daf_carryforward > 0:
            logger.info(
                f"Year {year}: DAF carryforward ${self._daf_carryforward:,.2f} "
                f"will be available in future years."
            )

        # ── Final federal tax — recalculate on full AGI including Roth conversion
        # and DAF itemized deduction excess.
        # Roth conversion is ordinary income; DAF excess reduces taxable income
        # when itemizing (deduction above standard deduction).
        logger.info("Stage 2 [7/8] computing final federal tax…")
        full_agi        = agi_before_conversion + roth_conversion + _prefund_amount
        taxable_income  = max(0, full_agi - std_deduction - daf_tax_excess)
        federal_tax, _, _ = self.tax_calculator.calculate_federal_tax(
            taxable_income, filing_status, year
        )

        # State tax on full AGI (wages + Roth conversion).
        # roth_conversion passed separately so PA/IL/MS can exempt it;
        # wages always remain taxable.
        state_tax = self.tax_calculator.calculate_state_tax(
            full_agi,
            state,
            year,
            filing_status=filing_status,
            roth_conversion=roth_conversion,
        )

        # Deduct state tax from cash balance
        balances = self._deduct_tax_from_balances(balances, state_tax, "State Tax", year)
        logger.info(f"Year {year}: Deducted state tax ${state_tax:,.2f} from cash")

        # Update strategy with calculated values
        logger.info(
            f"Stage 2 [8/8] done — AGI=${full_agi:,.0f}, "
            f"fed_tax=${federal_tax:,.0f}, roth_conv=${roth_conversion:,.0f}, "
            f"daf=${daf_contribution:,.0f}"
        )
        strategy.expenses = expenses  # Store expenses in strategy
        strategy.agi = full_agi
        strategy.magi = full_agi
        strategy.taxable_income = taxable_income
        strategy.federal_tax = federal_tax
        strategy.state_tax = state_tax
        strategy.fica_tax = fica_tax
        strategy.payroll_tax = fica_tax  # Payroll tax is FICA
        strategy.roth_conversion = roth_conversion
        strategy.conversion_executed = roth_conversion  # For dataframe display
        strategy.traditional_to_brokerage = _prefund_amount
        strategy.brokerage_replenishment = _prefund_amount
        strategy.traditional_withdrawal = _prefund_amount
        strategy.daf_contribution = daf_contribution
        strategy.daf_deductible   = daf_deductible

        # DAF tax strategy card — new contribution and/or carryforward active
        _s2_cf_prior = kwargs.get('daf_carryforward_prior', 0.0) or 0.0
        _s2_salt     = min(salt_cap_for(full_agi, year, filing_status),
                           state_tax + (locals().get('_property_tax') or 0.0))
        _s2_itemized = daf_deductible + _s2_salt
        if daf_contribution > 0 or float(_s2_cf_prior) > 0 or daf_deductible > 0:
            self._log_daf_tax_strategy(
                strategy=strategy,
                year=year,
                agi=full_agi,
                daf_contribution=daf_contribution,
                daf_cf_prior=float(_s2_cf_prior),
                daf_deductible=daf_deductible,
                daf_30pct_limit=full_agi * 0.30,
                daf_cf_new=daf_carryforward_new,
                salt=_s2_salt,
                state_tax=state_tax,
                property_tax=(locals().get('_property_tax') or 0.0),
                std_deduction=std_deduction,
                total_itemized=_s2_itemized,
                using_itemized=(_s2_itemized > std_deduction),
            )

        # Set contribution fields for display
        if prefer_roth_401k:
            strategy.wages_to_roth = contribution_401k
            strategy.wages_to_trad = 0.0
        else:
            strategy.wages_to_trad = contribution_401k
            strategy.wages_to_roth = 0.0
        
        strategy.cash_to_roth = contribution_roth + backdoor_roth_amount
        strategy.cash_to_brokerage = 0.0  # Stage 2 doesn't contribute to brokerage
        
        # Update balances after contributions and conversions
        if prefer_roth_401k:
            strategy.traditional_balance = (
                balances.traditional + employer_match - roth_conversion
            )
            strategy.roth_balance = (
                balances.roth + contribution_401k + contribution_roth +
                backdoor_roth_amount + roth_conversion
            )
        else:
            strategy.traditional_balance = (
                balances.traditional + contribution_401k + employer_match - roth_conversion
            )
            strategy.roth_balance = (
                balances.roth + contribution_roth + backdoor_roth_amount + roth_conversion
            )
        
        strategy.taxable_balance = balances.taxable
        strategy.cash_balance = balances.cash

        # Calculate take-home pay (uses final federal_tax including Roth conversion)
        take_home = wages - contribution_401k - contribution_roth - backdoor_roth_amount
        take_home -= federal_tax + state_tax + fica_tax + healthcare_costs
        
        # Add to cash if take-home exceeds expenses
        total_costs = expenses + healthcare_costs
        if take_home > total_costs:
            strategy.cash_balance += (take_home - total_costs)
        else:
            # If take-home doesn't cover expenses + healthcare, draw from cash
            shortfall = total_costs - take_home
            strategy.cash_balance -= shortfall
        
        # Log cash to Roth contribution
        stage2_cash_to_roth = (
            (contribution_401k if prefer_roth_401k else 0) + 
            contribution_roth + 
            backdoor_roth_amount
        )
        
        if stage2_cash_to_roth > 0:
            self._log_decision(
                strategy,
                'contribution_decisions',
                'Cash → Roth Contribution',
                f'Contribute ${stage2_cash_to_roth:,.0f} from take-home pay',
                'After-tax wages routed to Roth (Roth 401k and/or backdoor Roth IRA). '
                'Builds tax-free savings without early-withdrawal penalty.',
                roth_401k=contribution_401k if prefer_roth_401k else 0,
                roth_ira=contribution_roth,
                backdoor_roth=backdoor_roth_amount
            )
        
        logger.debug(
            f"Stage 2 complete: AGI=${strategy.agi:,.2f}, "
            f"Federal Tax=${federal_tax:,.2f}, "
            f"Roth Conversion=${roth_conversion:,.2f}, "
            f"Prefer Roth 401k={prefer_roth_401k}"
        )
        
        return strategy
    
    def _get_contribution_rates(self) -> dict[str, float]:
        """
        Get contribution rates from config.
        
        Returns:
            Dict with 'traditional', 'roth' rates (0-1)
        """
        try:
            from config import get_config_manager
            config_mgr = get_config_manager()
            
            trad_pct = float(config_mgr.get("income", "contribution_401k_percent", 10.0)) / 100.0
            roth_pct = float(config_mgr.get("income", "contribution_roth_percent", 5.0)) / 100.0
        except Exception:
            trad_pct, roth_pct = 0.10, 0.05
        
        # Clamp each rate to [0, 1]
        trad_pct = max(0.0, min(1.0, trad_pct))
        roth_pct = max(0.0, min(1.0, roth_pct))
        
        return {
            'traditional': trad_pct,
            'roth': roth_pct
        }
    
    def _calculate_fica_tax(self, wages: float) -> float:
        """
        Calculate FICA (Social Security + Medicare) taxes.
        
        Args:
            wages: Annual wages
            
        Returns:
            FICA tax amount
        """
        try:
            from calculations import calculate_payroll_taxes
            return calculate_payroll_taxes(wages)
        except ImportError:
            # Simple approximation: 7.65% (employee portion)
            return wages * 0.0765
    
    def _determine_contribution_type(
        self,
        wages: float,
        contribution_401k: float,
        balances: PortfolioBalances,
        expected_retirement_rate: float,
        filing_status: str,
        year: int
    ) -> tuple[bool, str]:
        """
        Determine whether to use Roth 401k or Traditional 401k.
        
        Decision logic:
        1. If Traditional > 2× Roth, prefer Roth 401k to rebalance
        2. If current marginal rate < expected retirement rate, prefer Roth 401k
        3. Otherwise (today's rate at or above retirement rate), prefer Traditional
        
        Today's rate is measured on wages before the deferral (the rate on the
        dollars being deferred).
        
        Args:
            wages: Annual wages
            contribution_401k: Unused; kept for signature compatibility
            balances: Current balances
            expected_retirement_rate: Expected tax rate in retirement
            filing_status: Filing status
            year: Current year
            
        Returns:
            Tuple of (prefer_roth_401k, reason)
        """
        # Check if Traditional balance is disproportionately large
        trad_heavy = (
            balances.roth > 0 and 
            balances.traditional > 2 * balances.roth
        )
        
        if trad_heavy:
            reason = (
                f"Traditional balance (${balances.traditional:,.0f}) exceeds 2× Roth "
                f"(${balances.roth:,.0f}). Redirecting 401k contributions to Roth to rebalance "
                "the tax-deferred vs tax-free ratio and reduce future RMD exposure."
            )
            logger.info(
                f"Year {year}: Traditional > 2× Roth — redirecting to Roth 401k"
            )
            return True, reason
        
        # Marginal rate on the dollars being deferred (wages before deferral)
        std_deduction = self.tax_calculator.calculate_standard_deduction(
            filing_status, year, 0, 0
        )
        preliminary_taxable = max(0, wages - std_deduction)
        _, preliminary_rate, _ = self.tax_calculator.calculate_federal_tax(
            preliminary_taxable, filing_status, year
        )
        
        if preliminary_rate < expected_retirement_rate:
            return True, (
                f"Current marginal rate ({preliminary_rate:.1%}) is below the expected "
                f"retirement rate ({expected_retirement_rate:.1%}). Paying tax now at the "
                "lower rate and withdrawing tax-free later favors Roth 401k."
            )
        return False, (
            f"Current marginal rate ({preliminary_rate:.1%}) is at or above the expected "
            f"retirement rate ({expected_retirement_rate:.1%}). Deferring tax now at the "
            "higher rate favors Traditional 401k."
        )
    
    def _calculate_backdoor_roth(
        self,
        strategy: YearlyStrategy,
        agi: float
    ) -> float:
        """
        Calculate backdoor Roth IRA contribution if income exceeds limit.
        
        Args:
            strategy: YearlyStrategy to log decisions to
            agi: AGI before conversion
            
        Returns:
            Backdoor Roth amount
        """
        # Look up IRA limits for this strategy year from ira_limits.csv
        try:
            from load_data import get_ira_limits
            _df = get_ira_limits(strategy.year)
            if not _df.empty:
                roth_income_limit = int(_df["roth_phaseout_end_mfj"].iloc[0])
                ira_contribution_limit = int(_df["ira_contribution_base"].iloc[0])
            else:
                logger.warning(
                    f"IRA limits not found for year {strategy.year}, using fallback constants"
                )
                roth_income_limit = _ROTH_IRA_INCOME_LIMIT_FALLBACK
                ira_contribution_limit = _IRA_CONTRIBUTION_LIMIT_FALLBACK
        except Exception as e:
            logger.warning(f"Could not load IRA limits for year {strategy.year}: {e}")
            roth_income_limit = _ROTH_IRA_INCOME_LIMIT_FALLBACK
            ira_contribution_limit = _IRA_CONTRIBUTION_LIMIT_FALLBACK

        if agi > roth_income_limit:
            backdoor_amount = ira_contribution_limit

            logger.info(
                f"Year {strategy.year}: AGI ${agi:,.0f} exceeds Roth IRA limit — "
                f"executing backdoor Roth ${backdoor_amount:,.0f}"
            )

            self._log_decision(
                strategy,
                'contribution_decisions',
                'Backdoor Roth IRA',
                f'Execute ${backdoor_amount:,.0f} backdoor Roth',
                f'AGI (${agi:,.0f}) exceeds the direct Roth IRA income limit (${roth_income_limit:,.0f}). '
                'Executing backdoor Roth: contribute to empty Traditional IRA then immediately convert, '
                'achieving Roth tax treatment without the income restriction.',
                agi=agi,
                income_limit=roth_income_limit,
                amount=backdoor_amount
            )

            return backdoor_amount
        else:
            self._log_decision(
                strategy,
                'contribution_decisions',
                'Backdoor Roth IRA',
                'Direct Roth IRA contribution eligible',
                f'AGI (${agi:,.0f}) is below the Roth IRA income limit (${roth_income_limit:,.0f}); '
                'backdoor Roth not needed.',
                agi=agi
            )
            return 0.0
    
    def _calculate_prep_roth_conversion(
        self,
        strategy: YearlyStrategy,
        balances: PortfolioBalances,
        agi: float,
        std_deduction: float,
        max_rate: float,
        upper_bracket: float,
        max_conversion_rate: float,
        age_primary: int,
        filing_status: str,
        year: int
    ) -> float:
        """
        Calculate optimal Roth conversion during prep phase using BETR.
        
        Args:
            strategy: YearlyStrategy to log decisions to
            balances: Current balances
            agi: AGI before conversion
            std_deduction: Standard deduction
            max_rate: Current marginal tax rate
            upper_bracket: Upper limit of current bracket
            max_conversion_rate: Maximum rate for conversions
            age_primary: Primary person's age
            filing_status: Filing status
            year: Current year
            
        Returns:
            Optimal conversion amount
        """
        if balances.traditional <= 0 or max_rate > max_conversion_rate:
            return 0.0

        # Determine the target bracket ceiling.
        # max_conversion_rate may be higher than the current marginal rate (e.g.
        # config says 32% but wages only put us in the 24% bracket).  In that
        # case we want to fill all the way up to the 32% bracket top, not just
        # the 24% top.  We probe the tax calculator at
        #   (max_conversion_rate_bracket_floor + $1)
        # to get the upper bound of the target bracket.
        if max_conversion_rate > max_rate:
            # Find the top of the max_conversion_rate bracket by probing at a
            # taxable-income level known to be inside it.  We use
            #   upper_bracket (top of current bracket) + $1
            # and keep stepping up until the returned rate matches or we overshoot.
            probe_income = upper_bracket + 1  # just above current bracket top
            _, probe_rate, probe_upper = self.tax_calculator.calculate_federal_tax(
                probe_income, filing_status, year
            )
            # Walk up until we reach the target rate bracket.
            # Guard: stop if probe_upper stops advancing (unknown filing_status /
            # year with no bracket data returns constant values → infinite loop).
            _prev_upper = None
            while probe_rate < max_conversion_rate and probe_upper < 2_000_000:
                if probe_upper == _prev_upper:
                    logger.warning(
                        f"Stage 2 bracket probe stalled at ${probe_upper:,.0f} "
                        f"(probe_rate={probe_rate}, filing_status={filing_status!r}, "
                        f"year={year}). Using current bracket top as target."
                    )
                    break
                _prev_upper = probe_upper
                probe_income = probe_upper + 1
                _, probe_rate, probe_upper = self.tax_calculator.calculate_federal_tax(
                    probe_income, filing_status, year
                )
            target_bracket_top = probe_upper
        else:
            target_bracket_top = upper_bracket

        # BUG FIX: conversion room is target bracket ceiling minus current
        # taxable income.  The old formula subtracted std_deduction a second
        # time (agi already represents gross income; std_ded is subtracted once
        # to get taxable_income, not twice).
        current_taxable_income = max(0, agi - std_deduction)
        conversion_room = max(0, target_bracket_top - current_taxable_income)

        if conversion_room < 10000:
            return 0.0

        # Propose conversion: lesser of room or 10% of traditional balance
        proposed_conversion = min(
            conversion_room,
            balances.traditional * 0.10
        )
        
        if proposed_conversion < 1000:
            return 0.0
        
        # Use BETR to validate conversion
        try:
            from betr_roth_conversion import calculate_betr, BETRInputs
            
            betr_inputs = BETRInputs(
                current_marginal_rate=max_rate,
                expected_future_rate=max_conversion_rate,
                conversion_amount=proposed_conversion,
                traditional_ira_balance=balances.traditional,
                pay_from_taxable=True,
                taxable_account_balance=balances.taxable,
                years_to_withdrawal=max(1, 73 - age_primary),
                annual_return=0.07
            )
            
            betr_results = calculate_betr(betr_inputs)
            
            if betr_results.conversion_recommended:
                logger.info(
                    f"Stage 2 Prep Roth conversion: ${proposed_conversion:,.0f} "
                    f"(BETR: {betr_results.betr:.2%}, rate: {max_rate:.1%})"
                )
                
                self._log_decision(
                    strategy,
                    'roth_conversion',
                    'BETR Conversion (Stage 2 Prep)',
                    f'Convert ${proposed_conversion:,.0f}',
                    'BETR recommends converting while still employed: current rate is at or below '
                    'the expected retirement rate, so paying tax now is cheaper than paying it '
                    'on RMDs later. Capped at 10% of Traditional balance.',
                    betr=betr_results.betr,
                    current_rate=max_rate,
                    expected_rate=max_conversion_rate,
                    amount=proposed_conversion
                )
                
                return proposed_conversion
            else:
                logger.debug(
                    f"BETR analysis shows conversion not beneficial: "
                    f"BETR={betr_results.betr:.2%}"
                )
                return 0.0
                
        except ImportError:
            logger.warning("BETR module not available, skipping conversion analysis")
            return 0.0
        except Exception as e:
            logger.error(f"Error in BETR calculation: {e}")
            return 0.0
    
    def _calculate_preretirement_healthcare(
        self,
        year: int,
        age_primary: int,
        age_spouse: int
    ) -> float:
        """
        Calculate pre-retirement healthcare costs for employed individuals.

        In the retirement year the premium is prorated by the fraction of the
        year the person is still employed (from their configured retirement date).

        Args:
            year: Current year
            age_primary: Primary person's age
            age_spouse: Spouse's age

        Returns:
            Total annual healthcare costs (prorated in retirement year)
        """
        try:
            from config import get_config_manager
            config_mgr = get_config_manager()

            total_cost = 0.0

            # Person 1 healthcare — prorate by fraction of year still employed
            p1_fraction = config_mgr.get_retirement_fraction(1, year)
            if p1_fraction > 0:
                coverage_type = config_mgr.get("healthcare", "person1_preretirement_coverage_type", "None")
                if coverage_type != "None":
                    monthly_premium = float(config_mgr.get("healthcare", "person1_preretirement_insurance_monthly", 0))
                    prorated = monthly_premium * 12 * p1_fraction
                    total_cost += prorated
                    logger.debug(
                        f"Person 1 pre-retirement healthcare: ${prorated:,.2f}/year "
                        f"(${monthly_premium * 12:,.2f} × {p1_fraction:.1%}, {coverage_type})"
                    )

            # Person 2 healthcare — prorate by fraction of year still employed
            p2_fraction = config_mgr.get_retirement_fraction(2, year)
            if p2_fraction > 0:
                coverage_type = config_mgr.get("healthcare", "person2_preretirement_coverage_type", "None")
                if coverage_type != "None":
                    monthly_premium = float(config_mgr.get("healthcare", "person2_preretirement_insurance_monthly", 0))
                    prorated = monthly_premium * 12 * p2_fraction
                    total_cost += prorated
                    logger.debug(
                        f"Person 2 pre-retirement healthcare: ${prorated:,.2f}/year "
                        f"(${monthly_premium * 12:,.2f} × {p2_fraction:.1%}, {coverage_type})"
                    )

            if total_cost > 0:
                logger.info(f"Year {year}: Pre-retirement healthcare costs: ${total_cost:,.2f}")

            return total_cost

        except Exception as e:
            logger.warning(f"Error calculating pre-retirement healthcare: {e}")
            return 0.0

# Made with Bob
