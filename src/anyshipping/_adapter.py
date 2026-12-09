"""Helpers for adapter authors: explicit unit conversion and defensive JSON reading."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime
from decimal import ROUND_CEILING, Decimal, InvalidOperation

from anyshipping.enums import IssueSource, Operation, Severity
from anyshipping.errors import InvalidRequest, ProviderProtocolError
from anyshipping.models import Issue

__all__ = [
    "GRAMS_PER_OUNCE",
    "MM_PER_INCH",
    "as_bool",
    "as_decimal",
    "as_dict",
    "as_int",
    "as_list",
    "as_str",
    "ceil_to",
    "grams_to_ounces",
    "mm_to_inches",
    "parse_iso_date",
    "unsupported_field",
]

GRAMS_PER_OUNCE = Decimal("28.349523125")  # exact (avoirdupois ounce)
MM_PER_INCH = Decimal("25.4")  # exact


def ceil_to(value: Decimal, step: Decimal) -> Decimal:
    """Round *up* to a multiple of ``step`` (never under-declare a mass or a dimension)."""
    return (value / step).to_integral_value(rounding=ROUND_CEILING) * step


def grams_to_ounces(grams: int, *, step: Decimal = Decimal("0.1")) -> Decimal:
    return ceil_to(Decimal(grams) / GRAMS_PER_OUNCE, step)


def mm_to_inches(mm: int, *, step: Decimal = Decimal("0.1")) -> Decimal:
    return ceil_to(Decimal(mm) / MM_PER_INCH, step)


def _protocol(provider: str, operation: Operation, what: str) -> ProviderProtocolError:
    return ProviderProtocolError(
        f"unexpected response shape ({what})",
        provider=provider,
        operation=operation,
        code="unexpected_shape",
    )


def as_dict(value: object, provider: str, operation: Operation, what: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise _protocol(provider, operation, what)
    return value


def as_list(value: object, provider: str, operation: Operation, what: str) -> list[object]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise _protocol(provider, operation, what)
    return value


def as_str(value: object, provider: str, operation: Operation, what: str) -> str:
    if not isinstance(value, str) or not value:
        raise _protocol(provider, operation, what)
    return value


def opt_str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def as_int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def as_bool(value: object) -> bool | None:
    return value if isinstance(value, bool) else None


def as_decimal(value: object, provider: str, operation: Operation, what: str) -> Decimal:
    """Decimal from a JSON string/number (numbers are parsed as Decimal by the transport)."""
    if isinstance(value, bool):
        raise _protocol(provider, operation, what)
    if isinstance(value, Decimal | int | str):
        try:
            result = Decimal(value)
        except InvalidOperation:
            raise _protocol(provider, operation, what) from None
        if result.is_finite():
            return result
    raise _protocol(provider, operation, what)


def parse_iso_date(value: object) -> date | None:
    """Date part of an ISO 8601 date or datetime string; None if absent or unparsable."""
    if not isinstance(value, str) or not value:
        return None
    try:
        if len(value) == 10:
            return date.fromisoformat(value)
        return datetime.fromisoformat(value).date()
    except ValueError:
        return None


def unsupported_field(provider: str, field_path: str, operation: Operation) -> InvalidRequest:
    """The request carries data this provider cannot receive; refusing beats silently dropping."""
    return InvalidRequest(
        "the request contains a field this provider cannot represent",
        provider=provider,
        operation=operation,
        code="unsupported_field",
        issues=(
            Issue(
                code="unsupported_field",
                message="field cannot be sent to this provider without losing information",
                field_path=field_path,
                severity=Severity.ERROR,
                source=IssueSource.ADAPTER,
            ),
        ),
    )
