"""Migration helpers for Karrio users (no dependency on Karrio).

Karrio (``karrio`` on PyPI, LGPL-3.0) was archived in November 2026. These helpers convert
between Karrio-shaped data (the dicts produced by ``karrio.lib.to_dict`` / the Karrio REST API)
and anyshipping models, so applications can migrate incrementally:

* inbound: Karrio ``Address``/``Parcel``/``Customs``/``RateRequest``/``ShipmentRequest`` dicts ->
  anyshipping models;
* outbound: anyshipping results -> Karrio ``RateDetails``/``ShipmentDetails``/``TrackingDetails``/
  ``Message`` dicts (for code or storage still expecting Karrio shapes);
* configuration: Karrio ``carrier_name``/``carrier_id``/``test_mode`` -> anyshipping DSN.

No code is copied from Karrio; only its public data vocabulary is mirrored.

Conversion is lossless or fails: a populated Karrio field without an anyshipping equivalent raises
:class:`KarrioConversionError` listing the field paths, unless the caller explicitly lists it in
``ignore``. Karrio floats are converted through their shortest ``repr`` and masses/dimensions are
rounded *up* to whole grams/millimetres.
"""

from __future__ import annotations

import base64
import re
from collections.abc import Collection, Mapping
from datetime import date, datetime
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from typing import Literal

from anyshipping.enums import (
    CustomsContents,
    DocumentType,
    IssueSource,
    PurchaseStatus,
    ShipmentStatus,
)
from anyshipping.errors import InvalidRequest
from anyshipping.models import (
    Address,
    CustomsDeclaration,
    CustomsItem,
    Dimensions,
    Issue,
    Money,
    Parcel,
    Party,
    PurchaseResult,
    RateQuote,
    ServicePreferences,
    ShipmentRequest,
    TrackingSnapshot,
)

__all__ = [
    "KARRIO_TO_STATUS",
    "STATUS_TO_KARRIO",
    "KarrioConversionError",
    "customs_from_karrio",
    "dsn_from_karrio",
    "issues_to_karrio_messages",
    "parcel_from_karrio",
    "party_from_karrio",
    "purchase_to_karrio",
    "rate_to_karrio",
    "request_from_karrio",
    "tracking_to_karrio",
]

type KarrioDict = Mapping[str, object]
type ValueSemantics = Literal["unit", "line_total"]

#: anyshipping status -> Karrio ``TrackingStatus`` name. ``EXCEPTION`` has no Karrio
#: equivalent and maps to ``"unknown"`` (the provider code is kept on each event).
STATUS_TO_KARRIO: Mapping[ShipmentStatus, str] = {
    ShipmentStatus.UNKNOWN: "unknown",
    ShipmentStatus.PRE_TRANSIT: "pending",
    ShipmentStatus.PICKED_UP: "picked_up",
    ShipmentStatus.IN_TRANSIT: "in_transit",
    ShipmentStatus.ON_HOLD: "on_hold",
    ShipmentStatus.DELIVERY_DELAYED: "delivery_delayed",
    ShipmentStatus.OUT_FOR_DELIVERY: "out_for_delivery",
    ShipmentStatus.READY_FOR_PICKUP: "ready_for_pickup",
    ShipmentStatus.DELIVERY_FAILED: "delivery_failed",
    ShipmentStatus.DELIVERED: "delivered",
    ShipmentStatus.EXCEPTION: "unknown",
    ShipmentStatus.RETURN_TO_SENDER: "return_to_sender",
    ShipmentStatus.CANCELLED: "cancelled",
}
#: Karrio ``TrackingStatus`` name -> anyshipping status.
KARRIO_TO_STATUS: Mapping[str, ShipmentStatus] = {
    "unknown": ShipmentStatus.UNKNOWN,
    "pending": ShipmentStatus.PRE_TRANSIT,
    "picked_up": ShipmentStatus.PICKED_UP,
    "in_transit": ShipmentStatus.IN_TRANSIT,
    "on_hold": ShipmentStatus.ON_HOLD,
    "delivery_delayed": ShipmentStatus.DELIVERY_DELAYED,
    "out_for_delivery": ShipmentStatus.OUT_FOR_DELIVERY,
    "ready_for_pickup": ShipmentStatus.READY_FOR_PICKUP,
    "delivery_failed": ShipmentStatus.DELIVERY_FAILED,
    "delivered": ShipmentStatus.DELIVERED,
    "return_to_sender": ShipmentStatus.RETURN_TO_SENDER,
    "cancelled": ShipmentStatus.CANCELLED,
}

_CONTENTS = {
    "documents": CustomsContents.DOCUMENTS,
    "gift": CustomsContents.GIFT,
    "sample": CustomsContents.SAMPLE,
    "merchandise": CustomsContents.MERCHANDISE,
    "return_merchandise": CustomsContents.RETURNED_GOODS,
    "other": CustomsContents.OTHER,
}
_GRAMS = {
    "G": Decimal(1),
    "KG": Decimal(1000),
    "LB": Decimal("453.59237"),
    "OZ": Decimal("28.349523125"),
}
_MM = {"MM": Decimal(1), "CM": Decimal(10), "IN": Decimal("25.4")}
_ALWAYS_IGNORED = frozenset({"id", "metadata", "validate_location", "validation", "object_type"})


class KarrioConversionError(InvalidRequest):
    """Some populated Karrio fields cannot be represented without losing information."""

    default_code = "karrio_conversion_error"


class _Ctx:
    def __init__(self, ignore: Collection[str]) -> None:
        self.ignore = frozenset(ignore)
        self.issues: list[Issue] = []

    def unmapped(self, path: str, reason: str = "no anyshipping equivalent") -> None:
        if path not in self.ignore:
            self.issues.append(
                Issue(
                    code="karrio_unmapped_field",
                    message=reason,
                    field_path=path,
                    source=IssueSource.CORE,
                )
            )

    def check_leftovers(self, data: KarrioDict, used: Collection[str], prefix: str) -> None:
        for key, value in data.items():
            if key in used or key in _ALWAYS_IGNORED or _empty(value):
                continue
            self.unmapped(f"{prefix}.{key}")

    def raise_if_any(self) -> None:
        if self.issues:
            raise KarrioConversionError(
                f"{len(self.issues)} Karrio field(s) cannot be converted without loss",
                issues=tuple(self.issues),
            )


def _empty(value: object) -> bool:
    return value is None or value is False or value in ("", [], {}, ())


def _text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value)
    return text if text.strip() else None


def _decimal(value: object, path: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise KarrioConversionError(f"missing or invalid number at {path}")
    try:
        result = Decimal(repr(value)) if isinstance(value, float) else Decimal(str(value))
    except InvalidOperation:
        raise KarrioConversionError(f"invalid number at {path}") from None
    if not result.is_finite():
        raise KarrioConversionError(f"invalid number at {path}")
    return result


def _to_int_units(value: object, unit: object, table: Mapping[str, Decimal], path: str) -> int:
    if not isinstance(unit, str) or unit.upper() not in table:
        raise KarrioConversionError(f"missing or unknown unit for {path}")
    amount = _decimal(value, path) * table[unit.upper()]
    return int(amount.to_integral_value(rounding=ROUND_CEILING))


# ------------------------------------------------------------------------------------------------
# Karrio -> anyshipping
# ------------------------------------------------------------------------------------------------


def _party(data: KarrioDict, path: str, ctx: _Ctx) -> Party:
    person, company = _text(data.get("person_name")), _text(data.get("company_name"))
    name = person or company
    if name is None:
        raise KarrioConversionError(f"{path}: person_name or company_name is required")
    lines = tuple(
        line
        for line in (_text(data.get("address_line1")), _text(data.get("address_line2")))
        if line is not None
    )
    for key in ("street_number", "suite", "federal_tax_id", "state_tax_id"):
        if not _empty(data.get(key)):
            ctx.unmapped(
                f"{path}.{key}",
                "merge it into an address line explicitly (format is country-specific)"
                if key in ("street_number", "suite")
                else "tax identifiers are not modelled in v0.1",
            )
    ctx.check_leftovers(
        data,
        {
            "person_name",
            "company_name",
            "address_line1",
            "address_line2",
            "city",
            "postal_code",
            "country_code",
            "state_code",
            "email",
            "phone_number",
            "residential",
            "street_number",
            "suite",
            "federal_tax_id",
            "state_tax_id",
        },
        path,
    )
    country = _text(data.get("country_code"))
    if country is None or not lines:
        raise KarrioConversionError(f"{path}: country_code and address_line1 are required")
    return Party(
        name=name,
        organization=company if person else None,
        phone=_text(data.get("phone_number")),
        email=_text(data.get("email")),
        address=Address(
            country_code=country,
            lines=lines,
            city=_text(data.get("city")),
            postal_code=_text(data.get("postal_code")),
            administrative_area=_text(data.get("state_code")),
            # Karrio defaults ``residential`` to False, which means "unknown" in practice.
            residential=True if data.get("residential") is True else None,
        ),
    )


def party_from_karrio(data: KarrioDict, *, ignore: Collection[str] = ()) -> Party:
    """Karrio ``Address`` (which also carries the contact) -> :class:`Party`."""
    ctx = _Ctx(ignore)
    party = _party(data, "address", ctx)
    ctx.raise_if_any()
    return party


def _parcel(data: KarrioDict, path: str, ctx: _Ctx) -> Parcel:
    mass = _to_int_units(data.get("weight"), data.get("weight_unit"), _GRAMS, f"{path}.weight")
    dims_raw = [data.get(k) for k in ("length", "width", "height")]
    dimensions = None
    if any(v is not None for v in dims_raw):
        if any(v is None for v in dims_raw):
            raise KarrioConversionError(f"{path}: length, width and height must be given together")
        unit = data.get("dimension_unit")
        length, width, height = (
            _to_int_units(v, unit, _MM, f"{path}.{k}")
            for v, k in zip(dims_raw, ("length", "width", "height"), strict=True)
        )
        dimensions = Dimensions(length_mm=length, width_mm=width, height_mm=height)
    ctx.check_leftovers(
        data,
        {
            "weight",
            "weight_unit",
            "length",
            "width",
            "height",
            "dimension_unit",
            "reference_number",
        },
        path,
    )
    return Parcel(mass_g=mass, dimensions=dimensions, reference=_text(data.get("reference_number")))


def parcel_from_karrio(data: KarrioDict, *, ignore: Collection[str] = ()) -> Parcel:
    """Karrio ``Parcel`` -> :class:`Parcel` (units converted, rounded up)."""
    ctx = _Ctx(ignore)
    parcel = _parcel(data, "parcel", ctx)
    ctx.raise_if_any()
    return parcel


def _customs(
    data: KarrioDict, path: str, ctx: _Ctx, commodity_values: ValueSemantics
) -> CustomsDeclaration:
    raw_type = _text(data.get("content_type"))
    contents = _CONTENTS.get((raw_type or "").lower())
    if contents is None:
        raise KarrioConversionError(f"{path}.content_type is missing or unknown")
    items = []
    commodities = data.get("commodities")
    if not isinstance(commodities, list) or not commodities:
        raise KarrioConversionError(f"{path}.commodities must be a non-empty list")
    for index, raw in enumerate(commodities):
        cpath = f"{path}.commodities[{index}]"
        if not isinstance(raw, Mapping):
            raise KarrioConversionError(f"{cpath} must be an object")
        title, description = _text(raw.get("title")), _text(raw.get("description"))
        if title and description and title != description:
            ctx.unmapped(f"{cpath}.title", "title and description differ; keep one explicitly")
        text = description or title
        quantity = raw.get("quantity", 1)
        if text is None or not isinstance(quantity, int) or quantity <= 0:
            raise KarrioConversionError(f"{cpath}: description/title and quantity are required")
        currency = _text(raw.get("value_currency"))
        if currency is None:
            raise KarrioConversionError(f"{cpath}.value_currency is required")
        value = _decimal(raw.get("value_amount"), f"{cpath}.value_amount")
        unit_value = value if commodity_values == "unit" else value / quantity
        unit_mass = None
        if raw.get("weight") is not None:
            grams = _decimal(raw.get("weight"), f"{cpath}.weight") * _GRAMS.get(
                str(raw.get("weight_unit") or "").upper(), Decimal(-1)
            )
            if grams < 0:
                raise KarrioConversionError(f"{cpath}.weight_unit is missing or unknown")
            per_unit = grams if commodity_values == "unit" else grams / quantity
            unit_mass = int(per_unit.to_integral_value(rounding=ROUND_CEILING))
        ctx.check_leftovers(
            raw,
            {
                "title",
                "description",
                "quantity",
                "value_amount",
                "value_currency",
                "weight",
                "weight_unit",
                "hs_code",
                "origin_country",
                "sku",
            },
            cpath,
        )
        items.append(
            CustomsItem(
                description=text,
                quantity=quantity,
                unit_value=Money(amount=unit_value, currency=currency),
                unit_mass_g=unit_mass,
                origin_country=_text(raw.get("origin_country")),
                hs_code=_text(raw.get("hs_code")),
                sku=_text(raw.get("sku")),
            )
        )
    ctx.check_leftovers(
        data,
        {
            "content_type",
            "content_description",
            "commodities",
            "certify",
            "signer",
            "incoterm",
            "invoice",
        },
        path,
    )
    return CustomsDeclaration(
        contents=contents,
        contents_explanation=_text(data.get("content_description")),
        items=tuple(items),
        certify=data.get("certify") is True,
        signer=_text(data.get("signer")),
        incoterm=_text(data.get("incoterm")),
        invoice_number=_text(data.get("invoice")),
    )


def customs_from_karrio(
    data: KarrioDict, *, commodity_values: ValueSemantics, ignore: Collection[str] = ()
) -> CustomsDeclaration:
    """Karrio ``Customs`` -> :class:`CustomsDeclaration`.

    ``commodity_values`` must state whether your Karrio ``value_amount``/``weight`` were per unit
    or per line: the Karrio model does not define it, and guessing would corrupt a declaration.
    """
    ctx = _Ctx(ignore)
    customs = _customs(data, "customs", ctx, commodity_values)
    ctx.raise_if_any()
    return customs


def request_from_karrio(
    data: KarrioDict,
    *,
    commodity_values: ValueSemantics | None = None,
    ignore: Collection[str] = (),
) -> ShipmentRequest:
    """Karrio ``RateRequest`` or ``ShipmentRequest`` -> :class:`ShipmentRequest`.

    Karrio ``ShipmentRequest.service`` becomes a service preference: quote, then
    :func:`anyshipping.select_quote` with that service, then purchase explicitly. Karrio's
    combined "create = select + buy" call is intentionally not reproduced.
    """
    ctx = _Ctx(ignore)
    shipper, recipient = data.get("shipper"), data.get("recipient")
    parcels = data.get("parcels")
    if not isinstance(shipper, Mapping) or not isinstance(recipient, Mapping):
        raise KarrioConversionError("shipper and recipient are required")
    if not isinstance(parcels, list) or not parcels:
        raise KarrioConversionError("parcels must be a non-empty list")
    customs = None
    raw_customs = data.get("customs")
    if isinstance(raw_customs, Mapping) and raw_customs:
        if commodity_values is None:
            raise KarrioConversionError(
                "commodity_values ('unit' or 'line_total') is required to convert customs"
            )
        customs = _customs(raw_customs, "customs", ctx, commodity_values)
    services = data.get("services") or ()
    if not isinstance(services, list | tuple):
        raise KarrioConversionError("services must be a list")
    service = _text(data.get("service"))
    preferences = ServicePreferences(
        services=tuple(str(s) for s in services) + ((service,) if service else ())
    )
    ctx.check_leftovers(
        data,
        {"shipper", "recipient", "parcels", "customs", "services", "service", "reference"},
        "request",
    )
    request = ShipmentRequest(
        sender=_party(shipper, "request.shipper", ctx),
        recipient=_party(recipient, "request.recipient", ctx),
        parcels=tuple(
            _parcel(p, f"request.parcels[{i}]", ctx) if isinstance(p, Mapping) else _bad(i)
            for i, p in enumerate(parcels)
        ),
        customs=customs,
        customer_reference=_text(data.get("reference")),
        service_preferences=preferences,
    )
    ctx.raise_if_any()
    return request


def _bad(index: int) -> Parcel:
    raise KarrioConversionError(f"request.parcels[{index}] must be an object")


_DSN_ACCOUNT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")


def dsn_from_karrio(*, carrier_name: str, carrier_id: str, test_mode: bool) -> str:
    """Karrio connection settings -> anyshipping DSN (credentials stay in OPTIONS).

    Karrio's ``carrier_id`` (a connection alias) becomes the DSN account alias; ``test_mode``
    becomes ``?mode=test`` / ``?mode=live`` (live still requires ``allow_live=True``).
    """
    if not _DSN_ACCOUNT.fullmatch(carrier_id):
        raise KarrioConversionError(
            "carrier_id is not a valid account alias ([A-Za-z0-9][A-Za-z0-9_.-]{0,63})"
        )
    return f"{carrier_name.lower()}://{carrier_id}?mode={'test' if test_mode else 'live'}"


# ------------------------------------------------------------------------------------------------
# anyshipping -> Karrio
# ------------------------------------------------------------------------------------------------


def rate_to_karrio(quote: RateQuote) -> dict[str, object]:
    """:class:`RateQuote` -> Karrio ``RateDetails`` dict. Amounts stay :class:`Decimal`."""
    estimate = quote.estimated_delivery
    return {
        "carrier_name": quote.provider,
        "carrier_id": quote.account,
        "service": quote.service_code or quote.service,
        "currency": quote.total.currency,
        "total_charge": quote.total.amount,
        "extra_charges": [
            {
                "name": c.description or c.kind.value,
                "amount": c.amount.amount,
                "currency": c.amount.currency,
                "charge_type": c.kind.value,
            }
            for c in quote.charges
        ],
        "transit_days": estimate.max_days if estimate else None,
        "estimated_delivery": estimate.estimated_date.isoformat()
        if estimate and estimate.estimated_date
        else None,
        "meta": {
            "carrier": quote.carrier,
            "service_name": quote.service,
            "test_mode": quote.environment.value == "test",
        },
        "id": quote.quote_id,
    }


def _label_type(media_type: str) -> str:
    if "pdf" in media_type:
        return "PDF"
    if "png" in media_type:
        return "PNG"
    if "zpl" in media_type:
        return "ZPL"
    return media_type


def purchase_to_karrio(result: PurchaseResult) -> dict[str, object]:
    """Successful :class:`PurchaseResult` -> Karrio ``ShipmentDetails`` dict.

    Inline documents become base64 ``docs``; provider-hosted documents become
    ``docs.extra_documents`` entries with their (sensitive) URL.
    """
    if result.status is not PurchaseStatus.PURCHASED:
        raise KarrioConversionError("only PURCHASED results map to Karrio ShipmentDetails")
    label = next(d for d in result.documents if d.type is DocumentType.LABEL)
    invoice = next((d for d in result.documents if d.type is DocumentType.INVOICE), None)

    def b64(content: bytes | None) -> str | None:
        return base64.b64encode(content).decode() if content is not None else None

    extra = [
        {"category": d.type.value, "format": _label_type(d.media_type), "url": d.locator.url}
        for d in result.documents
        if d.content is None and d.locator is not None
    ]
    return {
        "carrier_name": result.ref.provider,
        "carrier_id": result.ref.account,
        "tracking_number": result.tracking[0].tracking_number if result.tracking else None,
        "shipment_identifier": result.ref.external_id,
        "label_type": _label_type(label.media_type),
        "docs": {
            "label": b64(label.content),
            "invoice": b64(invoice.content) if invoice else None,
            "extra_documents": extra,
        },
        "meta": {
            "carrier": result.carrier,
            "service": result.service,
            "test_mode": result.ref.environment.value == "test",
        },
    }


def tracking_to_karrio(snapshot: TrackingSnapshot) -> dict[str, object]:
    """:class:`TrackingSnapshot` -> Karrio ``TrackingDetails`` dict (events newest first)."""
    events = []
    for e in reversed(snapshot.events):
        when = e.occurred_at or e.occurred_local
        date_part: str | None = None
        time_part: str | None = None
        if isinstance(when, datetime):
            date_part, time_part = when.date().isoformat(), when.strftime("%H:%M")
        elif isinstance(when, date):
            date_part = when.isoformat()
        events.append(
            {
                "date": date_part,
                "time": time_part,
                "timestamp": e.occurred_at.isoformat() if e.occurred_at else None,
                "description": e.description,
                "code": e.provider_status_code,
                "location": e.location,
                "status": STATUS_TO_KARRIO[e.status],
            }
        )
    return {
        "carrier_name": snapshot.ref.provider,
        "carrier_id": snapshot.ref.account,
        "tracking_number": snapshot.ref.tracking_number,
        "events": events,
        "delivered": snapshot.status is ShipmentStatus.DELIVERED,
        "status": STATUS_TO_KARRIO[snapshot.status],
        "estimated_delivery": snapshot.estimated_delivery.isoformat()
        if snapshot.estimated_delivery
        else None,
    }


def issues_to_karrio_messages(
    issues: Collection[Issue], *, carrier_name: str, carrier_id: str
) -> list[dict[str, object]]:
    """Diagnostics -> Karrio ``Message`` dicts."""
    return [
        {
            "carrier_name": carrier_name,
            "carrier_id": carrier_id,
            "message": i.message,
            "code": i.code,
            "level": i.severity.value,
            "details": {"field_path": i.field_path, "source": i.source.value},
        }
        for i in issues
    ]
