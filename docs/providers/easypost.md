# EasyPost adapter (`easypost://`)

Status: **implemented, offline fixture-tested only.** It has never been exercised against an EasyPost
account by this project. Do not rely on it for production without a sanctioned sandbox validation (see
"Open verification items").

## API and sources (checked 2026-12-09/10)

- Base URL `https://api.easypost.com/v2`. JSON bodies wrapped in the object name (`{"shipment": {…}}`).
- Docs: <https://docs.easypost.com/docs/shipments>, `/docs/refunds`, `/docs/trackers`, `/docs/errors`,
  `/docs/addresses`, `/docs/parcels`, `/docs/customs-infos`, `/docs/authentication`.
- Corroborating sources (read, not copied):
  - official SDK `easypost` 10.9.1 (MIT): `services/shipment_service.py`, `requestor.py`, `constant.py`;
  - Karrio's `karrio.easypost` 2026.1.33 connector (LGPL-3.0, read only).

## Authentication and environments

- HTTP Basic, with the API key as username and an empty password, as documented in the API docs and used by
  the Karrio connector. The official SDK sends `Authorization: Bearer <key>` instead. We follow the
  documented Basic scheme.
- Test and production keys exist. Every EasyPost object carries `"mode": "test" | "production"`. The adapter
  maps DSN `mode=test` to `test` and `mode=live` to `production`. **Any response whose `mode` differs from the
  configured environment raises `ProviderProtocolError(code="environment_mismatch")`**, so a production key
  behind a test DSN fails closed.

## Operations

| Operation | HTTP | Notes |
| --- | --- | --- |
| `quote` / `aquote` | `POST /shipments` | Creates a **non-purchased Shipment object** upstream. It is not side-effect-free, and no free-of-charge or validity period is documented. Never retried. |
| `purchase` / `apurchase` | `POST /shipments/{id}/buy` with `{"rate": {"id": "<rate_id>"}}` | Attempted exactly once. |
| `get_purchase` / `aget_purchase` | `GET /shipments/{id}` | Documented safe read with bounded retries. This is the reconciliation method. |
| `refund` / `arefund` | `POST /shipments/{id}/refund` | Route from the official SDK. Not a guaranteed reversal of a charge. |
| documents download | — | `UNSUPPORTED`: label hosts are not documented, so nothing is fetched. Locators are returned instead. |
| multi-parcel, pickup, address verification | — | `UNSUPPORTED`. A multi-parcel request raises `InvalidRequest(code="multi_parcel_unsupported")`. |

### Idempotency

EasyPost documents **no** idempotency mechanism, and the official SDK sends no idempotency header. The
`idempotency_key` is therefore **not sent**. The facade still requires it so the host binds and persists its
intent. A purchase that times out, breaks the connection after sending, or returns 5xx/408 raises
`PurchaseOutcomeUnknown` with `reconciliation_ref` pointing at the shipment. Call `get_purchase`: a
`postage_label` means it was bought.

## Mapping (domain → EasyPost)

- `Party` / `Address`:
  - `name`; `organization` → `company`;
  - `lines[0..1]` → `street1/street2`;
  - `city`; `administrative_area` → `state`; `postal_code` → `zip`; `country_code` → `country`;
  - `phone`, `email`, `residential`.
  - More than two lines, or a `dependent_locality`, raises `InvalidRequest(code="unsupported_field")`
    rather than silently rewriting the address.
  - `verify*` keys are **never** sent: their mere presence triggers verification, even with value `false`.
- `Parcel`:
  - grams → ounces as `Decimal(g) / 28.349523125`;
  - mm → inches as `Decimal(mm) / 25.4`;
  - both **rounded up** to 0.1 so nothing is under-declared, and sent as strings.
- Customs:
  - required for cross-border shipments with `customs=None`, which raises
    `InvalidRequest(code="customs_declaration_required")`; `CustomsNotApplicable` sends no customs;
  - `contents` → `contents_type`; `certify` → `customs_certify`; `signer` → `customs_signer`;
  - `non_delivery` → `non_delivery_option`; `restriction` → `restriction_type`/`restriction_comments`;
  - `export_filing_reference` → `eel_pfc`;
  - items: `value` = `unit_value × quantity`, `weight` = ounces of `unit_mass_g × quantity`,
    `hs_tariff_number`, `origin_country`, `code` (= SKU);
  - `incoterm` and `invoice_number` have no EasyPost `customs_info` field and are rejected.
- `customer_reference` → `reference`.

## Mapping (EasyPost → domain)

- Each `rates[]` entry becomes a `RateQuote`:
  - `quote_id` = rate id;
  - `upstream_context` = `{shipment_id, rate_id}`;
  - `total` = `rate`, parsed as Decimal from the string, with `currency`;
  - `delivery_days`, `delivery_date` and `delivery_date_guaranteed` go into `DeliveryEstimate`;
  - `charges` stays empty because EasyPost does not break the rate down;
  - `expires_at = None` because no expiry is documented. Hosts can set `quote_max_age`.
- `messages[]` (carrier rating errors) become diagnostics, giving `PARTIAL` when some rates exist and
  `NO_SERVICE` when none do. A rate that cannot be parsed is skipped with an `unparseable_rate` diagnostic and
  is never invented.
- Purchase:
  - `PURCHASED` only if `postage_label` carries at least one label URL (`label_url`, `label_pdf_url`,
    `label_zpl_url`, `label_epl2_url`). Otherwise `UNKNOWN_OUTCOME` with warning `no_label_present`;
  - a `selected_rate.id` that differs from the selected quote gives `UNKNOWN_OUTCOME` +
    `selected_rate_mismatch`, for manual review;
  - `tracking_code` + `tracker.id` become a provider-scoped `TrackingRef`;
  - `forms[]` with `form_type == "commercial_invoice"` gives an `INVOICE` document; other forms give `OTHER`;
  - `charged = None`: the actual charge is not derived, because `fees` semantics are unverified;
  - `refund_status` is surfaced as an info warning.
- Refund `refund_status`: `submitted` → `PENDING`, `refunded` → `APPROVED`, `rejected` → `REJECTED`,
  anything else → `UNKNOWN`.
- Errors:
  - body `{"error": {"code", "message", "errors": [ {field, message, suggestion} | "string" ]}}` becomes
    `issues`, with `code` = EasyPost error code;
  - 401 → `ProviderAuthenticationError`; 402/403 → `ProviderPermissionError`; 429 →
    `ProviderRateLimited`; other 4xx → `ProviderRejectedRequest`;
  - 5xx/408 → `ProviderUnavailable` on reads, `OperationOutcomeUnknown` on mutations;
  - an `error` object inside a 2xx response is treated as a rejection;
  - the request id is read from `x-ep-request-uuid` when present (header name not documented).

## Units, timeouts and limits

Defaults (all `OPTIONS`):
- timeouts: `connect_timeout=5`, `read_timeout=30`, `write_timeout=30`, `pool_timeout=5`,
  `total_timeout=60`;
- `max_read_attempts=3` (reads only);
- `max_response_bytes=5 MB`.

The base URL is fixed and cannot be overridden.

## Open verification items (need a sanctioned test-mode sandbox)

1. Customs item `value` and `weight`: are they **line totals**? The adapter assumes yes.
2. Exact `forms[]` shape and `form_type` values.
3. `fees` semantics, if we ever want to populate `charged`.
4. Request-id header name.
5. Rate-limit behaviour (429 and `Retry-After` are not documented by EasyPost).
6. Whether creating shipments in test mode has quota or cost implications.

## Testing

- `tests/providers/test_easypost.py` and the conformance suite (sync and async).
- Fixtures in `tests/fixtures/easypost/` are **synthetic**, authored after the documented shapes. Negative
  fixtures cover 401, 422 with mixed `errors[]`, an error inside a 2xx, and a production-mode response.
- No sandbox test has been run yet.

### Sandbox validation (opt-in, test mode only)

`tests/integration/test_easypost_sandbox.py` (marker `sandbox`) is excluded from default runs and from CI.
It runs only when both variables are set:
- `ANYSHIPPING_SANDBOX_APPROVED=1`;
- `EASYPOST_TEST_API_KEY`, which must start with `EZTK`. Any other prefix aborts collection before a
  single request is sent, and the key is never printed.

```bash
ANYSHIPPING_SANDBOX_APPROVED=1 EASYPOST_TEST_API_KEY="$(cat ~/.config/anyshipping/easypost-test-key)" \
  uv run pytest -m sandbox tests/integration -v
```

What it does:
- Only `api.easypost.com` (and loopback) is reachable; pytest-socket keeps every other host blocked.
- Domestic US→US quote, explicit cheapest-USPS selection, purchase, `get_purchase` and refund, in sync and
  in native async.
- The same flow for an international US→CA shipment with customs. It records how EasyPost echoes customs
  `value`/`weight` (open item 1) and the `forms[]` shape (item 2).
- A test key behind a `?mode=live` DSN must raise `environment_mismatch`, and an invalid key must raise
  `ProviderAuthenticationError`.
- Three test-mode labels are bought and all are refunded. EasyPost does not charge test-mode labels.
- Structural observations (paths with ids masked, status codes, headers present, rates, customs echo,
  forms, fees, refund status) go to `reports/sandbox/easypost-observations.json`. Keys, names, addresses
  and document URLs are never recorded.
- Addresses are fictitious streets with real postal codes, 555-01xx phone numbers and `example.com`
  mailboxes.
