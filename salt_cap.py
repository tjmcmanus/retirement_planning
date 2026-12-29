"""SALT (State and Local Tax) deduction cap calculator with MAGI phaseout.

Tax-year parameters are loaded once from ``salt_tax_parameters.csv``; all
calculations use the loaded dictionary (no file or network lookups at
calculation time). To support a new tax year, add a row to the CSV.
"""

import csv
from pathlib import Path

DEFAULT_CSV_PATH = Path(__file__).with_name("salt_tax_parameters.csv")

PARAMETER_FIELDS = ("base_cap", "mfs_cap", "phaseout_threshold", "phaseout_rate", "floor_cap")


def load_tax_parameters(csv_file_path):
    """Load SALT parameters from a CSV file.

    Args:
        csv_file_path: Path to a CSV with columns tax_year, base_cap, mfs_cap,
            phaseout_threshold, phaseout_rate, floor_cap.

    Returns:
        dict mapping int tax_year -> dict of float parameters
        (base_cap, mfs_cap, phaseout_threshold, phaseout_rate, floor_cap).
    """
    parameters = {}
    with open(csv_file_path, newline="") as f:
        for row in csv.DictReader(f):
            year = int(row["tax_year"])
            parameters[year] = {field: float(row[field]) for field in PARAMETER_FIELDS}
    return parameters


def _get_year_parameters(tax_year, parameters_dict):
    """Return the parameter dict for ``tax_year`` or raise a clear error."""
    try:
        return parameters_dict[tax_year]
    except KeyError:
        available = ", ".join(str(y) for y in sorted(parameters_dict))
        raise ValueError(f"No SALT parameters for tax year {tax_year}. Available: {available}") from None


def _select_base_cap(params, filing_status):
    """Return mfs_cap for 'mfs' filers, base_cap for all others."""
    return params["mfs_cap"] if filing_status == "mfs" else params["base_cap"]


def calculate_salt_cap(magi, tax_year, filing_status, parameters_dict):
    """Calculate the applicable SALT deduction cap.

    cap = max(floor_cap, base_cap - max(0, (MAGI - phaseout_threshold) * phaseout_rate))

    Args:
        magi: Modified adjusted gross income (float).
        tax_year: Tax year (int).
        filing_status: "single", "mfj", or "mfs".
        parameters_dict: Result of ``load_tax_parameters``.

    Returns:
        The SALT deduction cap (float).
    """
    params = _get_year_parameters(tax_year, parameters_dict)
    base_cap = _select_base_cap(params, filing_status)
    reduction = max(0.0, (magi - params["phaseout_threshold"]) * params["phaseout_rate"])
    return max(params["floor_cap"], base_cap - reduction)


def calculate_magi_breakeven(tax_year, filing_status, parameters_dict):
    """Return the MAGI at which the SALT cap reaches the floor.

    breakeven = (base_cap - floor_cap) / phaseout_rate + phaseout_threshold,
    where base_cap is mfs_cap for "mfs" filers.
    """
    params = _get_year_parameters(tax_year, parameters_dict)
    base_cap = _select_base_cap(params, filing_status)
    return (base_cap - params["floor_cap"]) / params["phaseout_rate"] + params["phaseout_threshold"]


# Cap used for any tax year without a row in the CSV (the pre-2026 / post-2029 statutory $10,000 limit).
DEFAULT_SALT_CAP = 10_000.0

# Loaded once at import; salt_cap_for() only reads this dictionary.
_PARAMETERS = load_tax_parameters(DEFAULT_CSV_PATH)


def salt_cap_for(magi, tax_year, filing_status="married_filing_jointly"):
    """Return the SALT cap used by the planner's tax calculations.

    Uses the parameters loaded from ``salt_tax_parameters.csv``. Tax years with no row
    in the CSV get ``DEFAULT_SALT_CAP``.

    Args:
        magi: Modified adjusted gross income (float).
        tax_year: Tax year (int).
        filing_status: Any planner status name ("single", "married_filing_jointly",
            "married_filing_separately") or "single"/"mfj"/"mfs".
    """
    if int(tax_year) not in _PARAMETERS:
        return DEFAULT_SALT_CAP
    status = "mfs" if str(filing_status).lower() in ("mfs", "married_filing_separately") else "single"
    return calculate_salt_cap(magi, int(tax_year), status, _PARAMETERS)


# (tax_year, filing_status, magi, expected_cap)
TEST_CASES = [
    (2026, "single", 450_000, 40_400),
    (2026, "single", 550_000, 26_900),  # $13,500 phaseout
    (2026, "single", 701_000, 10_000),  # floor
    (2026, "mfs", 450_000, 20_200),
    (2026, "mfs", 520_000, 10_000),
    (2027, "single", 450_000, 40_804),
    (2027, "single", 612_730, 10_000),  # floor (breakeven)
]


def run_test_cases(parameters_dict):
    """Run and print the SALT cap test scenarios.

    Returns:
        List of (tax_year, filing_status, magi, expected, actual, passed) tuples.
    """
    results = []
    print(f"{'Tax Year':<9}{'Filing Status':<15}{'MAGI':>14}{'SALT Cap':>12}{'Expected':>12}  Result")
    print("-" * 70)
    for tax_year, status, magi, expected in TEST_CASES:
        actual = calculate_salt_cap(magi, tax_year, status, parameters_dict)
        passed = abs(actual - expected) < 0.01
        results.append((tax_year, status, magi, expected, actual, passed))
        print(
            f"{tax_year:<9}{status:<15}{magi:>14,.0f}{actual:>12,.0f}{expected:>12,.0f}  "
            f"{'PASS' if passed else 'FAIL'}"
        )
    return results


def main():
    """Load parameters from the CSV, run all test cases, and print breakevens."""
    parameters = load_tax_parameters(DEFAULT_CSV_PATH)
    run_test_cases(parameters)
    print("\nMAGI breakeven (cap reaches floor):")
    for year in sorted(parameters):
        for status in ("single", "mfs"):
            print(f"  {year} {status:<7}{calculate_magi_breakeven(year, status, parameters):>12,.0f}")


if __name__ == "__main__":
    main()
