"""Tests for salt_cap.py: the CSV-driven SALT cap and the shared salt_cap_for helper."""
import pytest

import salt_cap


@pytest.fixture(scope="module")
def params():
    return salt_cap.load_tax_parameters(salt_cap.DEFAULT_CSV_PATH)


def test_csv_loads_both_years(params):
    assert set(params) == {2026, 2027}
    assert params[2026]["base_cap"] == 40_400 and params[2027]["mfs_cap"] == 20_402


@pytest.mark.parametrize("year, status, magi, expected", [
    (2026, "single", 450_000, 40_400),
    (2026, "single", 550_000, 26_900),
    (2026, "single", 701_000, 10_000),
    (2026, "mfs", 450_000, 20_200),
    (2027, "single", 450_000, 40_804),
    (2027, "single", 612_730, 10_000),
])
def test_calculate_salt_cap(params, year, status, magi, expected):
    assert salt_cap.calculate_salt_cap(magi, year, status, params) == pytest.approx(expected)


def test_magi_breakeven_is_where_the_cap_reaches_the_floor(params):
    assert salt_cap.calculate_magi_breakeven(2027, "single", params) == pytest.approx(612_730)
    assert salt_cap.calculate_salt_cap(612_730, 2027, "single", params) == pytest.approx(10_000)


def test_salt_cap_for_maps_planner_statuses():
    assert salt_cap.salt_cap_for(450_000, 2026, "married_filing_jointly") == 40_400
    assert salt_cap.salt_cap_for(450_000, 2026, "single") == 40_400
    assert salt_cap.salt_cap_for(450_000, 2026, "married_filing_separately") == 20_200


def test_salt_cap_for_falls_back_to_10k_for_years_without_a_row():
    assert salt_cap.salt_cap_for(0, 2025, "single") == 10_000
    assert salt_cap.salt_cap_for(0, 2035, "single") == 10_000
