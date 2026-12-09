from __future__ import annotations

import pytest

from anyshipping import (
    Capabilities,
    Issue,
    Knowledge,
    Operation,
    ProviderRateLimited,
    PurchaseOutcomeUnknown,
    ShippingError,
)

pytestmark = pytest.mark.unit


def test_error_str_has_safe_context_only() -> None:
    exc = ProviderRateLimited(
        "rate limited",
        provider="easypost",
        operation=Operation.QUOTE,
        request_id="r1",
        retry_after=2.5,
        issues=(Issue(code="x", message="Jane Doe, 1 Secret Street"),),
    )
    text = str(exc)
    assert "provider=easypost" in text and "retry_after=2.5s" in text and "issues=1" in text
    assert "Secret Street" not in text and "Secret Street" not in repr(exc)
    assert exc.issues[0].message.startswith("Jane")


def test_default_codes_and_hierarchy() -> None:
    exc = PurchaseOutcomeUnknown()
    assert isinstance(exc, ShippingError)
    assert exc.code == "purchase_outcome_unknown"
    assert exc.reconciliation_ref is None
    assert str(ShippingError()) == "shipping_error"


def test_capabilities_default_unknown() -> None:
    caps = Capabilities({Operation.QUOTE: Knowledge.SUPPORTED})
    assert caps[Operation.REFUND] is Knowledge.UNKNOWN
    assert caps.supports(Operation.QUOTE) and not caps.supports(Operation.REFUND)
    assert len(caps) == len(Operation) and set(caps) == set(Operation)
    assert "quote" in repr(caps)
