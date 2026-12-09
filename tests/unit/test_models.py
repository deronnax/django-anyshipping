from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from anyshipping import (
    Address,
    CustomsContents,
    CustomsDeclaration,
    CustomsItem,
    CustomsNotApplicable,
    Dimensions,
    DocumentLocator,
    DocumentType,
    Environment,
    Money,
    Parcel,
    Party,
    ProviderRef,
    PurchaseResult,
    PurchaseStatus,
    QuoteOutcome,
    QuoteResult,
    ShipmentRequest,
    ShipmentStatus,
    ShippingDocument,
    TrackingEvent,
    TrackingRef,
)
from anyshipping.models import MAX_MASS_G, utc
from anyshipping.testing.data import domestic_request, international_request

pytestmark = pytest.mark.unit


def test_international_unicode_address_without_postal_code_or_state() -> None:
    a = Address(
        country_code="ie",
        lines=("Teach na Farraige", "Baile an Fheirtéaraigh"),
        city="Co. Chiarraí",
    )
    assert a.country_code == "IE"
    assert a.postal_code is None and a.administrative_area is None
    assert a.lines[1] == "Baile an Fheirtéaraigh"


@pytest.mark.parametrize("country", ["XX", "UK", "XK", "fra", "", "1A"])
def test_invalid_country(country: str) -> None:
    with pytest.raises(ValidationError):
        Address(country_code=country, lines=("x",))


@pytest.mark.parametrize("lines", [(), ("   ",), ("ok", "\x00bad")])
def test_invalid_lines(lines: tuple[str, ...]) -> None:
    with pytest.raises(ValidationError):
        Address(country_code="FR", lines=lines)


def test_party_contact_optional_and_not_invented() -> None:
    p = Party(name="Synthetic", address=Address(country_code="DE", lines=("Musterweg 1",)))
    assert p.phone is None and p.email is None
    with pytest.raises(ValidationError):
        Party(
            name="Synthetic", email="not an email", address=Address(country_code="DE", lines=("x",))
        )


@pytest.mark.parametrize(
    "amount", ["0.001", "1234567890.123456789", "0", "-1.5", 7, Decimal("3.10")]
)
def test_money_keeps_decimal_precision(amount: object) -> None:
    m = Money(amount=amount, currency="jpy")
    assert m.currency == "JPY"
    assert m.amount == Decimal(str(amount))


@pytest.mark.parametrize("amount", [1.1, True, "NaN", "Infinity", "abc"])
def test_money_rejects_floats_and_non_finite(amount: object) -> None:
    with pytest.raises(ValidationError):
        Money(amount=amount, currency="EUR")


@pytest.mark.parametrize("currency", ["EURO", "XXX", "ABC", ""])
def test_money_rejects_unknown_currency(currency: str) -> None:
    with pytest.raises(ValidationError):
        Money(amount="1", currency=currency)


@given(
    st.decimals(
        allow_nan=False,
        allow_infinity=False,
        places=6,
        min_value=Decimal("-1e9"),
        max_value=Decimal("1e9"),
    )
)
def test_money_json_roundtrip_is_exact(amount: Decimal) -> None:
    m = Money(amount=amount, currency="EUR")
    again = Money.model_validate_json(m.model_dump_json())
    assert again == m and again.amount == amount


@pytest.mark.parametrize("mass", [0, -1, MAX_MASS_G + 1, 1.5])
def test_parcel_mass_bounds(mass: object) -> None:
    with pytest.raises(ValidationError):
        Parcel(mass_g=mass)


def test_parcel_dimensions_must_be_complete_and_positive() -> None:
    with pytest.raises(ValidationError):
        Dimensions(length_mm=10, width_mm=0, height_mm=5)
    with pytest.raises(ValidationError):
        Dimensions(length_mm=10, width_mm=10)  # type: ignore[call-arg]


def test_customs_requires_explanation_and_signer() -> None:
    item = CustomsItem(
        description="Synthetic", quantity=1, unit_value=Money(amount="1", currency="EUR")
    )
    with pytest.raises(ValidationError):
        CustomsDeclaration(contents=CustomsContents.OTHER, items=(item,))
    with pytest.raises(ValidationError):
        CustomsDeclaration(contents=CustomsContents.GIFT, items=(item,), certify=True)
    with pytest.raises(ValidationError):
        CustomsDeclaration(contents=CustomsContents.GIFT, items=())


def test_unknown_customs_is_distinct_from_not_applicable() -> None:
    req = domestic_request()
    assert isinstance(req.customs, CustomsNotApplicable)
    unknown = req.model_copy(update={"customs": None})
    assert unknown.fingerprint() != req.fingerprint()


def test_request_roundtrip_and_fingerprint_ignores_metadata() -> None:
    req = international_request()
    again = ShipmentRequest.model_validate_json(req.model_dump_json())
    assert again == req
    assert again.fingerprint() == req.fingerprint()
    tagged = req.model_copy(update={"metadata": {"host": "note"}})
    assert tagged.fingerprint() == req.fingerprint()
    changed = req.model_copy(update={"customer_reference": "other"})
    assert changed.fingerprint() != req.fingerprint()


def test_fingerprint_contains_no_pii() -> None:
    req = international_request()
    fp = req.fingerprint()
    assert fp.startswith("sha256:") and len(fp) == 71
    assert "Synthetic" not in fp


def test_models_are_frozen() -> None:
    req = domestic_request()
    with pytest.raises(ValidationError):
        req.customer_reference = "x"  # type: ignore[misc]


def test_quote_result_invariants() -> None:
    with pytest.raises(ValidationError):
        QuoteResult(outcome=QuoteOutcome.QUOTED)
    with pytest.raises(ValidationError):
        QuoteResult(outcome=QuoteOutcome.PARTIAL, quotes=())
    assert QuoteResult(outcome=QuoteOutcome.NO_SERVICE).quotes == ()


def _ref() -> ProviderRef:
    return ProviderRef(
        provider="fake",
        account="default",
        environment=Environment.TEST,
        resource="shipment",
        external_id="x",
    )


def test_purchased_requires_a_label() -> None:
    with pytest.raises(ValidationError):
        PurchaseResult(ref=_ref(), status=PurchaseStatus.PURCHASED)
    assert PurchaseResult(ref=_ref(), status=PurchaseStatus.PENDING).documents == ()


def test_document_requires_payload_and_hides_url() -> None:
    with pytest.raises(ValidationError):
        ShippingDocument(type=DocumentType.LABEL, media_type="application/pdf")
    doc = ShippingDocument(
        type=DocumentType.LABEL,
        media_type="application/pdf",
        locator=DocumentLocator(url="https://files.example.invalid/signed?sig=abc"),
    )
    assert "sig=abc" not in repr(doc)
    binary = ShippingDocument(
        type=DocumentType.LABEL, media_type="image/png", content=b"\x89PNG\xff"
    )
    assert ShippingDocument.model_validate_json(binary.model_dump_json()) == binary


def test_tracking_ref_requires_a_key() -> None:
    with pytest.raises(ValidationError):
        TrackingRef(provider="fake", account="a", environment=Environment.TEST)


def test_tracking_event_time_handling() -> None:
    aware = TrackingEvent(
        status=ShipmentStatus.IN_TRANSIT, occurred_at=datetime(2026, 1, 1, 10, tzinfo=UTC)
    )
    local = TrackingEvent(status=ShipmentStatus.IN_TRANSIT, occurred_local=datetime(2026, 1, 1, 10))
    day = TrackingEvent(status=ShipmentStatus.IN_TRANSIT, occurred_local=date(2026, 1, 1))
    assert aware.occurred_local is None and local.occurred_at is None
    assert isinstance(day.occurred_local, date)
    with pytest.raises(ValidationError):
        TrackingEvent(status=ShipmentStatus.IN_TRANSIT, occurred_at=datetime(2026, 1, 1))
    with pytest.raises(ValidationError):
        TrackingEvent(
            status=ShipmentStatus.IN_TRANSIT,
            occurred_at=datetime(2026, 1, 1, tzinfo=UTC),
            occurred_local=date(2026, 1, 1),
        )


def test_utc_never_invents_offsets() -> None:
    with pytest.raises(ValueError, match="naive"):
        utc(datetime(2026, 1, 1))
    from datetime import timezone

    assert utc(datetime(2026, 1, 1, 12, tzinfo=timezone(timedelta(hours=2)))).hour == 10
