# Architecture

```text
Host application (Django / FastAPI / CLI / workers)
        |                      \
        v                       \ contrib.django: settings, checks, Tasks (read-only)
ShippingClient / TrackingClient  (sync + async, generic invariants only)
        |
registry (entry points) + DSN + typed settings + domain models (pure, no I/O)
        |
backend contracts: ShippingBackend / TrackingBackend (quote|aquote, purchase|apurchase, ...)
   |                 |                          |
 fake (in-memory)   HttpShippingBackend /      SyncShippingBackend /
                    HttpTrackingBackend        SyncTrackingBackend (thread wrappers)
                         |
              sans-I/O flows (EasyPost, Shippo, Ship24)
                         |
         transport: _Core + SyncTransport(httpx.Client) / AsyncTransport(httpx.AsyncClient)
```

## Packages

| Module | Role | Imports |
| --- | --- | --- |
| `anyshipping` (root) | Stable public API (`__all__`) | Pydantic only |
| `models`, `enums`, `errors`, `capabilities`, `config` | Domain, errors, DSN and settings | Pydantic only |
| `registry` | Entry-point discovery and validation | stdlib |
| `client` | Facades, `select_quote`, `create_backend` | core |
| `backends/`, `tracking/` | Contracts and built-ins (imported lazily by the registry) | adapters need `httpx` |
| `transport` | HTTP policy (requires the `http` extra) | `httpx` |
| `compat.karrio` | Karrio migration converters (no Karrio dependency) | core |
| `contrib.django` | Optional Django glue | Django |
| `testing` | Synthetic data and the public conformance suite | `pytest`, `pytest-asyncio` (contracts only) |

Importing `anyshipping` imports neither Django nor HTTPX, reads no settings and performs no I/O. This is
enforced by `tests/unit/test_import_hygiene.py`.

## Identity and binding

Every provider-issued value carries `(provider, account, environment)`:
- `ProviderRef` (plus `resource` and `external_id`);
- `RateQuote` (plus `request_fingerprint` and `upstream_context`);
- `TrackingRef`.

The facade checks this identity **before** calling a backend (`QuoteMismatch`). It also checks every result
**after** the call (`ProviderProtocolError` on a backend contract violation).

`ShipmentRequest.fingerprint()` is a SHA-256 of canonical JSON that excludes `metadata`. A quote can only
be purchased with the exact request it was quoted for.

## Lifecycles (independent)

- Quote: available → expired (`expires_at` or `quote_max_age`), or unavailable (`NO_SERVICE`).
- Purchase: `PENDING` / `PURCHASED` / `FAILED` / `UNKNOWN_OUTCOME`. `PURCHASED` requires a label document.
- Physical shipment: `ShipmentStatus`. Unknown codes map to `UNKNOWN`.
- Refund: `REQUESTED` / `PENDING` / `APPROVED` / `REJECTED` / `UNKNOWN`.
- Pushed updates (`TrackingUpdate`) are partial: only the events of one message, possibly late, duplicated
  or out of order. `status=None` means the message states no status.

## Failure semantics

| Situation | Result |
| --- | --- |
| Invalid request (universal or documented provider requirement) | `InvalidRequest` with structured `issues`, before any I/O |
| Provider answered, no service | `QuoteResult(outcome=NO_SERVICE)` (not an error) |
| Some carriers failed to rate | `QuoteResult(outcome=PARTIAL, diagnostics=…)` |
| Connection not established | `ProviderUnavailable(code="connect_failed")` (safe) |
| Read failure / 5xx on a safe read | bounded retries (jitter, `Retry-After`), then `ProviderUnavailable` |
| Ambiguous failure on a mutation (timeout after send, 5xx, deadline) | `OperationOutcomeUnknown` / `PurchaseOutcomeUnknown(reconciliation_ref=…)`; never retried |
| Async task cancelled | `CancelledError` propagates; treat a cancelled purchase as an unknown outcome |

## Plugins

Third-party backends register in `anyshipping.shipping_backends` / `anyshipping.tracking_backends`:
- names reserved for built-ins can only come from the `anyshipping` distribution;
- duplicate names are rejected;
- the loaded object must be a subclass of the right contract and declare the same `name`;
- hosts can restrict the available names with an allowlist.

Plugin authors reuse `anyshipping.testing.contracts` to prove conformance in both modes.

## Security and privacy notes

- Secrets travel only in typed `OPTIONS` (`SecretStr`) or come from a secret resolver. They never appear in
  DSNs, reprs, exception messages, logs or Django check output.
- Exception messages are authored by the library. Provider text is exposed only through `issues`, which may
  contain personal data and must not be shown to unrelated users.
- Base URLs are fixed per adapter. Dynamic path segments must be RFC 3986 unreserved characters. Redirects
  are never followed and responses are size-limited.
- Document URLs are kept as locators, excluded from `repr`. Downloading requires the explicit
  `fetch_document` helper with an exact host allowlist.
- Logs (`anyshipping.transport`, DEBUG) contain provider, method, path, status, attempt and duration only.
- Inbound webhooks are authenticated before their body is parsed. Secrets are compared as SHA-256 digests
  with `hmac.compare_digest`, against every configured secret without short-circuiting. The error never
  says which check failed.
