from decimal import Decimal

import pytest

from app.money import MAX_AMOUNT_MINOR, MoneyError, from_minor, parse_amount, to_minor


@pytest.mark.parametrize(
    ("amount", "currency", "expected"),
    [("10.50", "USD", 1050), ("0.10", "EUR", 10), ("10.500", "USD", 1050), ("500", "JPY", 500)],
)
def test_to_minor_converts_exactly(amount, currency, expected):
    assert to_minor(Decimal(amount), currency) == expected


@pytest.mark.parametrize(
    ("amount", "currency", "code"),
    [
        ("0", "USD", "invalid_amount"),
        ("-1.00", "USD", "invalid_amount"),
        ("NaN", "USD", "invalid_amount"),
        ("10.001", "USD", "too_many_decimals"),
        ("100.5", "JPY", "too_many_decimals"),
        ("10.00", "XYZ", "unknown_currency"),
        (str(MAX_AMOUNT_MINOR), "USD", "invalid_amount"),
    ],
)
def test_to_minor_rejects_bad_amounts(amount, currency, code):
    with pytest.raises(MoneyError) as excinfo:
        to_minor(Decimal(amount), currency)

    assert excinfo.value.code == code


@pytest.mark.parametrize(
    "raw", [10.5, True, "1e3", "1_000", " 5", "5\n", "-5", "abc", "", None, "9" * 41]
)
def test_parse_amount_rejects_floats_and_odd_formats(raw):
    with pytest.raises(MoneyError, match="invalid_amount"):
        parse_amount(raw)


@pytest.mark.parametrize(
    ("minor", "currency", "expected"),
    [(1050, "USD", "10.50"), (-1050, "USD", "-10.50"), (30, "USD", "0.30"), (0, "GBP", "0.00"),
     (500, "JPY", "500")],
)
def test_from_minor_formats_as_decimal_string(minor, currency, expected):
    assert from_minor(minor, currency) == expected
