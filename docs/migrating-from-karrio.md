# Migrating from Karrio

Karrio (`karrio` on PyPI) was archived on 2026-11-23 with no further releases or security patches.
anyshipping mirrors Karrio's vocabulary where it is safe to do so. It ships converters in
`anyshipping.compat.karrio`, which has no dependency on Karrio, so you can migrate incrementally.

## Concept map

| Karrio | anyshipping |
| --- | --- |
| `karrio.gateway["easypost"].create({..., "carrier_id": "warehouse", "test_mode": True})` | `ShippingClient.from_dsn("easypost://warehouse?mode=test", options={"api_key": ...})` (see `dsn_from_karrio`) |
| `carrier_name` | DSN scheme / `ProviderRef.provider` |
| `carrier_id` (connection alias) | DSN account alias / `ProviderRef.account` |
| `test_mode` | `?mode=test` / `?mode=live` (+ `allow_live=True`) |
| `karrio.plugins` entry points | `anyshipping.shipping_backends` / `anyshipping.tracking_backends` |
| `Rating.fetch(req).from_(gw).parse()` → `(rates, messages)` | `client.quote(req)` → `QuoteResult(quotes, diagnostics)` (or `await client.aquote(req)`) |
| `Shipment.create(req)` (selects by `service` **and buys**) | `client.quote(req)` → `select_quote(result, service=...)` → `client.purchase(req, quote, idempotency_key=...)` |
| `Tracking.fetch(...)` | `TrackingClient.get_status(ref)` / `aget_status` |
| `Address` (contact + address) | `Party` (`name`, `organization`, `phone`, `email`) + `Address` (`lines`, `city`, `postal_code`, `administrative_area`, `country_code`) |
| `Parcel(weight, weight_unit, length, …, dimension_unit)` floats | `Parcel(mass_g: int, dimensions: Dimensions(mm))` |
| `Customs(commodities, content_type, certify, signer, incoterm, invoice)` | `CustomsDeclaration(items, contents, certify, signer, incoterm, invoice_number)` |
| `RateDetails.total_charge: float` | `RateQuote.total: Money(Decimal, currency)` |
| `ShipmentDetails(tracking_number, shipment_identifier, docs)` | `PurchaseResult(ref, status, tracking, documents)` |
| `TrackingDetails.status` (`TrackingStatus`) | `TrackingSnapshot.status` (`ShipmentStatus`, a superset) |
| `Message(carrier_name, carrier_id, message, code)` | `Issue(code, message, field_path, severity, source)` |

## Behavioural differences (intentional)

- **No combined select-and-buy.** Karrio's `Shipment.create(service=…)` quoted, picked a rate and bought it
  in one call. anyshipping requires an explicit selected `RateQuote`, an `idempotency_key`, and the exact
  request the quote was bound to. A converted Karrio `service` becomes a service preference, which filters
  the quotes, plus `select_quote(service=…)`.
- **Money is `Decimal`** and floats are rejected. Converters turn Karrio floats into decimals through their
  shortest `repr` (e.g. `25.1` becomes `Decimal("25.1")`).
- **Units are integers** in grams and millimetres, always rounded **up** when converting.
- **Unknown stays unknown.** Karrio's default `residential=False` becomes `None`. A missing contact stays
  missing.
- **Ambiguous purchases** raise `PurchaseOutcomeUnknown` with a reconciliation reference. Never retry them
  blindly.
- **Status vocabulary:** Karrio `pending` corresponds to our `PRE_TRANSIT`. Our `EXCEPTION` has no Karrio
  equivalent and is exported as `"unknown"`; the provider code is kept on each event.

## Converters

```python
from anyshipping import ShippingClient, select_quote
from anyshipping.compat.karrio import (
    dsn_from_karrio, request_from_karrio, purchase_to_karrio, rate_to_karrio,
)

dsn = dsn_from_karrio(carrier_name="easypost", carrier_id="warehouse", test_mode=True)
request = request_from_karrio(
    karrio_shipment_request_dict,
    commodity_values="unit",          # REQUIRED when customs are present: were Karrio
                                      # value_amount/weight per unit or per line?
    ignore={"request.label_type"},    # explicitly accept dropping these fields
)
with ShippingClient.from_dsn(dsn, options={"api_key": api_key}) as client:
    quote = select_quote(client.quote(request), service=karrio_shipment_request_dict["service"])
    result = client.purchase(request, quote, idempotency_key=persisted_intent_id)
    legacy_shape = purchase_to_karrio(result)   # if downstream code still expects ShipmentDetails
```

Conversion is **lossless or it fails**. Any populated Karrio field without an equivalent raises
`KarrioConversionError`, which lists every offending `field_path`, unless you name the field in `ignore`.
Fields affected include `options`, `payment`, `duty`, `street_number`, `suite`, tax ids, `label_type`,
`packaging_type` and `is_return`. `street_number` and `suite` must be merged into address lines explicitly,
because the right order depends on the country.

Outbound helpers: `rate_to_karrio`, `purchase_to_karrio` (PURCHASED only; inline documents become base64
`docs`, hosted documents become `extra_documents` with their URL), `tracking_to_karrio` and
`issues_to_karrio_messages`. Status maps: `STATUS_TO_KARRIO` and `KARRIO_TO_STATUS`.

## Not covered yet

- Karrio's carrier breadth. Only EasyPost, Shippo (experimental) and Ship24 tracking exist.
- Pickups, manifests, address validation, duties calculation, insurance.
- Webhooks, except inbound Ship24 tracking events (`TrackingClient.receive_webhook`).
- A backend that talks to a self-hosted Karrio *server* (a possible future migration bridge).
