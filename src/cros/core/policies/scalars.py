"""Exact scalar parsing, shared by every policy loader.

One function, and it exists because of one hazard: ``0.35`` written unquoted in
YAML is a binary float, and it is not exactly thirty-five hundredths on any
machine. Every number in a policy file is an input to something that claims to
be reproducible - a score, a price, a duration a clip is cut to - so a float is
refused at the boundary rather than rounded somewhere downstream.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation


def exact_decimal(value: object, *, field: str) -> Decimal:
    """Parse a YAML scalar into an exact ``Decimal``, refusing floats."""
    if isinstance(value, float):
        raise ValueError(
            f"{field} must be quoted so it parses exactly (got the float {value!r}); "
            f'write "{value}" instead'
        )
    if isinstance(value, bool) or not isinstance(value, str | int | Decimal):
        raise ValueError(f"{field} must be a quoted decimal string or an integer, got {value!r}")
    try:
        return Decimal(value)
    except InvalidOperation as exc:
        raise ValueError(f"{field} is not a valid decimal: {value!r}") from exc
