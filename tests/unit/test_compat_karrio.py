from __future__ import annotations

import base64
from decimal import Decimal
from typing import Any

import pytest

from anyshipping import (
    CustomsContents,
    Environment,
    ShipmentStatus,
    ShippingClient,
    TrackingClient,
    TrackingRef,
    select_quote,
)
from anyshipping.compat.karrio import (
    KARRIO_TO_STATUS,
    STATUS_TO_KARRIO,
    KarrioConversionError,
    customs_from_karrio,
    dsn_from_karrio,
    issues_to_karrio_messages,
    parcel_from_karrio,
    party_from_karrio,
    purchase_to_karrio,
    rate_to_karrio,
    request_from_karrio,
    tracking_to_karrio,
)
from tests.conftest import FrozenClock

pytestmark = pytest.mark.unit

SHIPPER: dict[str, Any] = {
    "person_name": "Synthetic Sender",
    "company_name": "Example Shop (synthetic)",
    "address_line1": "1 rue de l'Exemple",
    "city": "Lyon",
    "postal_code": "69000",
    "country_code": "FR",
    "email": "sender@example.invalid",
    "phone_number": "+33100000000",
    "residential": False,
    "id": "adr_x",
}
RECIPIENT: dict[str, Any] = {
    "company_name": "Synthetic GmbH",
    "address_line1": "Beispielweg 1",
    "address_line2": "Hinterhaus",
    "city": "Berlin",
    "postal_code": "10115",
    "country_code": "DE",
    "residential": True,
}
PARCEL: dict[str, Any] = {
    "weight": 1.2,
    "weight_unit": "KG",
    "length": 30.0,
    "width": 20.5,
    "height": 10,
    "dimension_unit": "CM",
}


def test_party_mapping() -> None:
    p = party_from_karrio(SHIPPER)
    assert p.name == "Synthetic Sender" and p.organization == "Example Shop (synthetic)"
    assert p.address.residential is None  # Karrio's default False means "unknown"
    r = party_from_karrio(RECIPIENT)
    assert r.name == "Synthetic GmbH" and r.organization is None
    assert r.address.lines == ("Beispielweg 1", "Hinterhaus") and r.address.residential is True


def test_unmapped_fields_fail_unless_explicitly_ignored() -> None:
    data = {**SHIPPER, "street_number": "12", "federal_tax_id": "X1", "custom_thing": "y"}
    with pytest.raises(KarrioConversionError) as info:
        party_from_karrio(data)
    paths = {i.field_path for i in info.value.issues}
    assert paths == {"address.street_number", "address.federal_tax_id", "address.custom_thing"}
    ok = party_from_karrio(
        data, ignore={"address.street_number", "address.federal_tax_id", "address.custom_thing"}
    )
    assert ok.address.lines == ("1 rue de l'Exemple",)


def test_parcel_units_round_up() -> None:
    p = parcel_from_karrio(PARCEL)
    assert p.mass_g == 1200
    assert p.dimensions is not None and p.dimensions.width_mm == 205
    lb = parcel_from_karrio({"weight": 1, "weight_unit": "LB"})
    assert lb.mass_g == 454 and lb.dimensions is None
    oz = parcel_from_karrio({"weight": 0.1, "weight_unit": "oz", "reference_number": "P1"})
    assert oz.mass_g == 3 and oz.reference == "P1"
    for bad in (
        {"weight": 1},
        {"weight": 1, "weight_unit": "ST"},
        {"weight": 1, "weight_unit": "KG", "length": 1},
        {"weight": None, "weight_unit": "KG"},
        {"weight": float("nan"), "weight_unit": "KG"},
        {"weight": "abc", "weight_unit": "KG"},
    ):
        with pytest.raises(KarrioConversionError):
            parcel_from_karrio(bad)
    with pytest.raises(KarrioConversionError):
        parcel_from_karrio({**PARCEL, "packaging_type": "envelope"})


CUSTOMS: dict[str, Any] = {
    "content_type": "merchandise",
    "certify": True,
    "signer": "Synthetic Signer",
    "incoterm": "DDU",
    "invoice": "INV-1",
    "commodities": [
        {
            "title": "T-shirt",
            "quantity": 2,
            "value_amount": 25.0,
            "value_currency": "EUR",
            "weight": 0.4,
            "weight_unit": "KG",
            "hs_code": "6109.10",
            "origin_country": "PT",
            "sku": "TS-1",
        }
    ],
}


def test_customs_requires_declared_value_semantics() -> None:
    line = customs_from_karrio(CUSTOMS, commodity_values="line_total")
    item = line.items[0]
    assert item.unit_value.amount == Decimal("12.5") and item.unit_mass_g == 200
    unit = customs_from_karrio(CUSTOMS, commodity_values="unit")
    assert unit.items[0].unit_value.amount == Decimal("25.0") and unit.items[0].unit_mass_g == 400
    assert unit.contents is CustomsContents.MERCHANDISE and unit.incoterm == "DDU"
    assert unit.invoice_number == "INV-1"
    returned = customs_from_karrio(
        {**CUSTOMS, "content_type": "RETURN_MERCHANDISE"}, commodity_values="unit"
    )
    assert returned.contents is CustomsContents.RETURNED_GOODS


@pytest.mark.parametrize(
    "change",
    [
        {"content_type": "weird"},
        {"commodities": []},
        {"commodities": ["x"]},
        {
            "commodities": [
                {"title": "x", "quantity": 0, "value_amount": 1, "value_currency": "EUR"}
            ]
        },
        {"commodities": [{"title": "x", "quantity": 1, "value_amount": 1}]},
        {
            "commodities": [
                {
                    "title": "x",
                    "quantity": 1,
                    "value_amount": 1,
                    "value_currency": "EUR",
                    "weight": 1,
                }
            ]
        },
        {"duty": {"paid_by": "recipient"}},
        {
            "commodities": [
                {
                    "title": "a",
                    "description": "b",
                    "quantity": 1,
                    "value_amount": 1,
                    "value_currency": "EUR",
                }
            ]
        },
    ],
)
def test_customs_errors(change: dict[str, Any]) -> None:
    with pytest.raises(KarrioConversionError):
        customs_from_karrio({**CUSTOMS, **change}, commodity_values="unit")


def test_request_conversion_and_explicit_selection_flow() -> None:
    karrio_request = {
        "shipper": SHIPPER,
        "recipient": RECIPIENT,
        "parcels": [PARCEL],
        "service": "FAKE-EXPRESS",
        "reference": "order-1",
        "options": {},
    }
    req = request_from_karrio(karrio_request)
    assert req.service_preferences.services == ("FAKE-EXPRESS",)
    assert req.customer_reference == "order-1" and req.customs is None
    with ShippingClient.from_dsn(
        dsn_from_karrio(carrier_name="fake", carrier_id="default", test_mode=True),
        clock=FrozenClock(),
    ) as c:
        quote = select_quote(c.quote(req), service="FAKE-EXPRESS")
        purchase = c.purchase(req, quote, idempotency_key="intent-0001")
    details = purchase_to_karrio(purchase)
    assert details["carrier_name"] == "fake" and details["carrier_id"] == "default"
    assert base64.b64decode(details["docs"]["label"]).startswith(b"FAKE TEST ARTIFACT")  # type: ignore[index]
    rate = rate_to_karrio(quote)
    assert rate["total_charge"] == quote.total.amount and rate["service"] == "fake-express"
    assert rate["meta"]["test_mode"] is True  # type: ignore[index]


def test_request_conversion_errors() -> None:
    with pytest.raises(KarrioConversionError):
        request_from_karrio({"shipper": SHIPPER, "recipient": RECIPIENT, "parcels": []})
    with pytest.raises(KarrioConversionError):
        request_from_karrio({"shipper": None, "recipient": RECIPIENT, "parcels": [PARCEL]})
    with pytest.raises(KarrioConversionError):
        request_from_karrio({"shipper": SHIPPER, "recipient": RECIPIENT, "parcels": ["x"]})
    with pytest.raises(KarrioConversionError):
        request_from_karrio(
            {"shipper": SHIPPER, "recipient": RECIPIENT, "parcels": [PARCEL], "customs": CUSTOMS}
        )  # commodity_values missing
    with pytest.raises(KarrioConversionError) as info:
        request_from_karrio(
            {
                "shipper": SHIPPER,
                "recipient": RECIPIENT,
                "parcels": [PARCEL],
                "options": {"signature_confirmation": True},
                "label_type": "PDF",
            }
        )
    assert {i.field_path for i in info.value.issues} == {"request.options", "request.label_type"}
    req = request_from_karrio(
        {
            "shipper": SHIPPER,
            "recipient": RECIPIENT,
            "parcels": [PARCEL],
            "label_type": "PDF",
            "customs": CUSTOMS,
            "services": ["a"],
        },
        ignore={"request.label_type"},
        commodity_values="unit",
    )
    assert req.customs is not None and req.service_preferences.services == ("a",)
    with pytest.raises(KarrioConversionError):
        party_from_karrio({"address_line1": "x", "country_code": "FR"})
    with pytest.raises(KarrioConversionError):
        party_from_karrio({"person_name": "x", "country_code": "FR"})


def test_dsn_and_status_mappings() -> None:
    assert (
        dsn_from_karrio(carrier_name="EasyPost", carrier_id="warehouse", test_mode=False)
        == "easypost://warehouse?mode=live"
    )
    with pytest.raises(KarrioConversionError):
        dsn_from_karrio(carrier_name="easypost", carrier_id="bad id", test_mode=True)
    assert set(STATUS_TO_KARRIO) == set(ShipmentStatus)
    for name, status in KARRIO_TO_STATUS.items():
        assert STATUS_TO_KARRIO[status] == name


def test_tracking_and_messages_to_karrio() -> None:
    with TrackingClient.from_dsn("fake://default", clock=FrozenClock()) as t:
        snap = t.get_status(
            TrackingRef(
                provider="fake",
                account="default",
                environment=Environment.TEST,
                tracking_number="FAKE1",
            )
        )
    details = tracking_to_karrio(snap)
    events = details["events"]
    assert details["status"] == "in_transit" and details["delivered"] is False
    assert events[0]["date"] == "2026-01-06" and events[0]["time"] is None  # type: ignore[index]
    assert events[-1]["time"] == "09:00" and events[-1]["timestamp"]  # type: ignore[index]
    from anyshipping import Issue

    msgs = issues_to_karrio_messages(
        [Issue(code="c", message="m", field_path="f")], carrier_name="fake", carrier_id="default"
    )
    assert msgs[0]["code"] == "c" and msgs[0]["details"] == {"field_path": "f", "source": "core"}


def test_only_purchased_results_convert() -> None:
    with ShippingClient.from_dsn("fake://default", options={"scenario": "pending"}) as c:
        from anyshipping.testing.data import domestic_request

        req = domestic_request()
        p = c.purchase(req, c.quote(req).quotes[0], idempotency_key="intent-0001")
    with pytest.raises(KarrioConversionError):
        purchase_to_karrio(p)
