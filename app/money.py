"""Currency exponents and Decimal <-> integer minor-unit conversion. Floats never touch money."""

import re
from decimal import Decimal

# Allowlist: currency -> number of decimal places (minor-unit exponent).
CURRENCY_EXPONENTS = {"USD": 2, "EUR": 2, "GBP": 2, "INR": 2, "JPY": 0}

# Upper bound for a single amount, in minor units. Keeps every value far inside SQLite's
# 64-bit INTEGER range, so balances (sums) cannot overflow either.
MAX_AMOUNT_MINOR = 10**15

# Plain positive decimal: digits, optional fraction. No sign, exponent, underscores, NaN or Inf.
# Patterns are used with fullmatch(): with match(), "$" would also accept a trailing newline.
AMOUNT_PATTERN = re.compile(r"\d+(\.\d+)?")
MAX_AMOUNT_TEXT_LENGTH = 40


class MoneyError(ValueError):
    """Raised with one of the validation codes: invalid_amount, unknown_currency,
    too_many_decimals."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def parse_amount(raw: object) -> Decimal:
    """Turn a JSON value into a Decimal. Accepts a decimal string ("10.50") or an integer.

    JSON floats are refused: by the time Python sees them they are binary floats and may
    already have lost precision.
    """
    if isinstance(raw, bool):  # bool is a subclass of int in Python
        raise MoneyError("invalid_amount")
    if isinstance(raw, int):
        return Decimal(raw)
    if (
        isinstance(raw, str)
        and len(raw) <= MAX_AMOUNT_TEXT_LENGTH
        and AMOUNT_PATTERN.fullmatch(raw)
    ):
        return Decimal(raw)
    raise MoneyError("invalid_amount")


def to_minor(amount: Decimal, currency: str) -> int:
    """Convert a positive Decimal amount to integer minor units (e.g. 10.50 USD -> 1050)."""
    if currency not in CURRENCY_EXPONENTS:
        raise MoneyError("unknown_currency")
    exponent = CURRENCY_EXPONENTS[currency]
    max_amount = Decimal(MAX_AMOUNT_MINOR).scaleb(-exponent)
    if not amount.is_finite() or amount <= 0 or amount > max_amount:
        raise MoneyError("invalid_amount")
    quantized = amount.quantize(Decimal(1).scaleb(-exponent))  # e.g. Decimal("0.01") for USD
    if quantized != amount:  # a non-zero digit beyond the currency's decimal places
        raise MoneyError("too_many_decimals")
    return int(quantized.scaleb(exponent))


def from_minor(minor: int, currency: str) -> str:
    """Format signed minor units as a decimal string (e.g. -1050 USD -> "-10.50")."""
    return str(Decimal(minor).scaleb(-CURRENCY_EXPONENTS[currency]))
