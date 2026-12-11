# EasyPost adapter (`easypost://`)

Status: **implemented; validated against EasyPost test mode on 2026-12-11** (see "Sandbox validation").
It has never been used with a production key. Remaining open items are listed below.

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
    `issues`. The first issue carries the top-level EasyPost code. Field issues carry their own `code`
    when present (e.g. `E.ADDRESS.NOT_FOUND`), otherwise the top-level code;
  - 401, or 403 with an `APIKEY.*` code → `ProviderAuthenticationError`. EasyPost answers an unknown key
    with 403 `APIKEY.INACTIVE` (observed);
  - other 402/403 → `ProviderPermissionError`; 429 → `ProviderRateLimited`; other 4xx →
    `ProviderRejectedRequest`;
  - 5xx/408 → `ProviderUnavailable` on reads, `OperationOutcomeUnknown` on mutations;
  - an `error` object inside a 2xx response is treated as a rejection;
  - the request id is read from `x-ep-request-uuid`, which every sandbox response carried.
- Address verification: USPS verifies addresses **at purchase time, even in test mode**. A quote can
  succeed and the purchase then fail with 422 `ADDRESS.VERIFY.FAILURE` (`E.ADDRESS.NOT_FOUND`). That is a
  definite rejection (`ProviderRejectedRequest`), not an unknown outcome.

## Units, timeouts and limits

Defaults (all `OPTIONS`):
- timeouts: `connect_timeout=5`, `read_timeout=30`, `write_timeout=30`, `pool_timeout=5`,
  `total_timeout=60`;
- `max_read_attempts=3` (reads only);
- `max_response_bytes=5 MB`.

The base URL is fixed and cannot be overridden.

## Sandbox findings (EasyPost test mode, 2026-12-11)

Run of `tests/integration/test_easypost_sandbox.py`: 5 passed, 3 test-mode labels bought and refunded.

| Item | Finding |
| --- | --- |
| Commercial invoice | Downloaded once, manually, from the test-mode `form_url` (host `easypost-files.s3-us-west-2.amazonaws.com`) to read the customs values. It is not stored in the repository. |
| Routes and bodies | `POST /shipments` (201), `POST /shipments/{id}/buy` with `{"rate": {"id"}}` (200), `GET /shipments/{id}` (200) and `POST /shipments/{id}/refund` (200) behave as implemented, in sync and native async. |
| Basic authentication | Accepted. |
| `mode` | `"test"` on every object. A test key behind `?mode=live` is caught by the `environment_mismatch` guard. |
| Rating errors | Carriers that cannot rate (DHL eCS needs `options.merchant_id` or a customs item `code`; Canada Post only rates from Canada) appear in `messages[]` with `type: rate_error`, giving `PARTIAL`. |
| Refund | `refund_status: "submitted"` → `PENDING`. |
| `forms[]` (item 2) | International purchase returned one form with `form_type: "commercial_invoice"`. Keys: `id`, `object`, `mode`, `form_type`, `form_url`, `submitted_electronically`, `created_at`, `updated_at`. |
| `fees[]` (item 3) | `{type, amount, charged, refunded}` with `LabelFee` and `PostageFee`. Amounts are strings with 5 decimals and no currency field. After a submitted refund, `refunded` was still `false`. `charged` stays `None` until currency and refund semantics are confirmed. |
| Request id (item 4) | `x-ep-request-uuid` is present on every response, errors included. |
| Customs (item 1) | **Confirmed: `value` and `weight` are line totals.** Sent: quantity 2, `value: "25.0"`, `weight: "14.2"` oz (2 × 200 g). The test-mode commercial invoice shows unit value 12.50 USD, subtotal 25.00 USD, line weight 0.89 lb and total net weight 0.888 lb (= 14.2 oz). Responses echo `value` as a string and `weight` as a number. |

## Open verification items

1. Rate limits: no 429 was observed. `Retry-After` support is still unverified.
2. `fees` currency and refund semantics, before populating `charged`.
3. Whether test-mode shipments created by quotes have quota implications.

## Testing

- `tests/providers/test_easypost.py` and the conformance suite (sync and async).
- Fixtures in `tests/fixtures/easypost/` are **synthetic**, authored after the documented shapes. Negative
  fixtures cover 401, 422 with mixed `errors[]`, an error inside a 2xx, and a production-mode response.
- Sandbox validation ran on 2026-12-11 (see "Sandbox findings").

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
- USPS verifies addresses at purchase, so the US street addresses come from EasyPost's own official
  client-library test fixtures (`EasyPost/examples`, `fixtures/client-library-fixtures.json`). Names, phones
  (555-01xx) and mailboxes (`example.com`) are synthetic. The Canadian recipient is fictitious and was
  accepted.
