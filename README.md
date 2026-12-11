# anyshipping

A small, typed, provider-independent Python interface for ordinary, lawful parcel shipping: configure
provider accounts with DSN-like strings, request quotes, **explicitly** select one, purchase it once,
retrieve documents, and follow shipment status, using either **sync or async** APIs, with an optional thin
**Django** integration.

> Status: **alpha** (`0.1.0a1`); public APIs may still change. Only the EasyPost adapter has been validated
> against a provider (EasyPost test mode); see [Known limitations](#known-limitations).

- Framework-independent core: Pydantic v2 models, `Decimal` money, grams/millimetres, typed errors.
- Sync **and native async** (`quote` / `aquote`, …). Each provider is implemented once, as sans-I/O flows
  driven by `httpx.Client` or `httpx.AsyncClient`.
- Built-ins:
  - `fake` (deterministic, in-memory);
  - `easypost` (fixture-tested and validated against EasyPost test mode);
  - `shippo` (experimental, fixture-only);
  - tracking: `fake` and `ship24` (read-only).
- Plugins through standard entry points, plus a reusable conformance suite for plugin authors.
- Migration helpers for **Karrio** users ([guide](https://github.com/deronnax/django-anyshipping/blob/main/docs/migrating-from-karrio.md)).

## Install

```bash
pip install anyshipping                # core: fake backends only (depends on pydantic)
pip install "anyshipping[easypost]"    # + httpx for the EasyPost adapter
pip install "anyshipping[ship24]"      # + httpx for Ship24 tracking
pip install "anyshipping[django]"      # Django >= 5.2 integration (Tasks need Django >= 6.0)
pip install "anyshipping[all]"
```

Python 3.12 to 3.15.

## Quickstart (offline, fake backend)

<!-- quickstart:start -->
```python
import asyncio
from decimal import Decimal

from anyshipping import (
    Address, CustomsNotApplicable, Dimensions, Environment, Parcel, Party,
    PurchaseOutcomeUnknown, ShipmentRequest, ShippingClient, TrackingClient, TrackingRef,
    select_quote,
)

request = ShipmentRequest(
    sender=Party(name="Example Shop", email="shop@example.invalid",
                 address=Address(country_code="FR", lines=("1 rue de l'Exemple",),
                                 city="Lyon", postal_code="69000")),
    recipient=Party(name="Ada Example",          # phone/email are optional, never invented
                    address=Address(country_code="FR", lines=("2 avenue Fictive",),
                                    city="Paris", postal_code="75000")),
    parcels=(Parcel(mass_g=1200, dimensions=Dimensions(length_mm=300, width_mm=200, height_mm=100)),),
    customs=CustomsNotApplicable(reason="domestic"),
    customer_reference="order-1001",
)

with ShippingClient.from_dsn("fake://default") as shipping:
    result = shipping.quote(request)                        # never buys anything
    for q in result.quotes:
        print(q.service, q.total.amount, q.total.currency)  # Decimal amounts
    quote = select_quote(result, service="FAKE-ECONOMY")    # explicit selection, never by price
    # Persist your purchase intent (bound to this key) BEFORE the paid call:
    try:
        purchase = shipping.purchase(request, quote, idempotency_key="order-1001-label-1")
    except PurchaseOutcomeUnknown as exc:
        purchase = shipping.get_purchase(exc.reconciliation_ref)  # reconcile; never retry blindly
    print(purchase.status, purchase.documents[0].media_type)    # fake label = test artifact

with TrackingClient.from_dsn("fake://default") as tracking:
    snapshot = tracking.get_status(purchase.tracking[0])
    print(snapshot.status, [e.provider_status_code for e in snapshot.events])


async def main() -> None:                                   # same API, async flavour
    async with ShippingClient.from_dsn("fake://default") as shipping:
        result = await shipping.aquote(request)
        print(result.outcome, len(result.quotes))

asyncio.run(main())
```
<!-- quickstart:end -->

## DSN and settings

A DSN is a **configuration identifier**, never an HTTP URL:

```text
scheme://account[?mode=test|live]
fake://default
easypost://warehouse?mode=test
ship24://observability?mode=live
```

- `scheme`: registered backend name, case-insensitive and normalized to lowercase.
- `account`: an alias for one provider account, case-sensitive, matching `[A-Za-z0-9][A-Za-z0-9_.-]{0,63}`.
- `mode` is the only query key; it is case-sensitive and defaults to `test`. `live` also requires
  `allow_live=True`. A conflicting `OPTIONS["mode"]` fails closed.
- No percent-decoding is performed. Rejected: `%`, userinfo/credentials, ports or host overrides, paths
  (even a trailing `/`), `;params`, fragments, empty, duplicate or unknown query keys. Error messages never
  echo the DSN.
- Credentials come from `options` (validated per backend, unknown keys rejected, secrets held as
  `SecretStr`) or from a `secret_resolver(scheme, account, field) -> str | None`. Precedence: explicit
  `options` win over the resolver, which wins over schema defaults. Security-relevant keys (`base_url`,
  `host`, `url`, `mode`) cannot be overridden.

```python
ShippingClient.from_dsn("easypost://warehouse?mode=test",
                        options={"api_key": os.environ["EASYPOST_TEST_API_KEY"], "read_timeout": 20})
```

Common HTTP options:
- timeouts: `connect_timeout`, `read_timeout`, `write_timeout`, `pool_timeout`, `total_timeout`;
- `max_read_attempts` (safe reads only);
- `max_response_bytes`.

## Supported operations

Static capabilities say what an adapter *implements*, never what a given shipment is eligible for.

| Backend | quote | purchase | get_purchase | refund | customs | multi-parcel | documents | async |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `fake` | yes | yes | yes | yes | accepted | no | inline test artifact | native |
| `easypost` | yes | yes | yes | yes | yes | no | URL locators | native |
| `shippo` (experimental) | yes | yes (may be `PENDING`) | yes | yes | no | no | URL locators | native |

| Tracking backend | status by tracker id | by tracking number | register tracker | webhooks | async |
| --- | --- | --- | --- | --- | --- |
| `fake` | yes | yes | no | no | native |
| `ship24` | yes | yes | no (paid quota) | inbound, authenticated | native (webhooks: no I/O) |

Provider details, sources and assumptions:
- [EasyPost](https://github.com/deronnax/django-anyshipping/blob/main/docs/providers/easypost.md);
- [Shippo](https://github.com/deronnax/django-anyshipping/blob/main/docs/providers/shippo.md);
- [Ship24](https://github.com/deronnax/django-anyshipping/blob/main/docs/providers/ship24.md).

## Errors and lifecycles

```text
ShippingError
  ConfigurationError            bad DSN/settings, live not authorized, unknown backend
  UnsupportedOperation          not implemented by this backend (never simulated)
  InvalidRequest                universal or documented provider requirement (.issues)
  QuoteExpired / QuoteMismatch  stale quote; quote/ref bound to another request/account/environment
  ProviderError
    ProviderAuthenticationError / ProviderPermissionError
    ProviderRejectedRequest     permanent: do not retry unchanged
    ProviderRateLimited         .retry_after
    ProviderUnavailable         transient; request known not to have had an effect (or a read)
    ProviderProtocolError       malformed/unexpected response, environment mismatch
    OperationOutcomeUnknown     a mutation may or may not have happened (.reconciliation_ref)
      PurchaseOutcomeUnknown    reconcile with get_purchase or review manually before any new attempt
```

Exceptions carry only safe context: `provider`, `operation`, `code`, `request_id`, `retry_after`. Provider
text lives in `issues`, which may contain personal data.

Lifecycles:
- quotes: `QUOTED` / `PARTIAL` / `NO_SERVICE`, plus expiry;
- purchases: `PENDING` / `PURCHASED` / `FAILED` / `UNKNOWN_OUTCOME`; a purchased label is not proof of
  pickup;
- shipments: `ShipmentStatus`; unknown codes stay `UNKNOWN`;
- refunds: `REQUESTED` / `PENDING` / `APPROVED` / `REJECTED` / `UNKNOWN`; a refund is not a guaranteed
  reversal.

Retries: only documented safe reads are retried (bounded, with jitter and `Retry-After`). Purchases, refunds
and quote POSTs are attempted once. There is never an automatic fallback to another provider.

## Writing a plugin

```toml
# your package's pyproject.toml
[project.entry-points."anyshipping.shipping_backends"]
acme = "acme_shipping.backend:AcmeBackend"
```

```python
from typing import ClassVar
from pydantic import SecretStr
from anyshipping import HttpShippingBackend, HttpSettings, Capabilities, Operation, Knowledge
from anyshipping.transport import HttpRequest

class AcmeSettings(HttpSettings):
    api_key: SecretStr

class AcmeBackend(HttpShippingBackend):
    name: ClassVar[str] = "acme"
    base_url: ClassVar[str] = "https://api.acme.example/v1"   # fixed, never configurable
    Settings = AcmeSettings
    capabilities = Capabilities({Operation.QUOTE: Knowledge.SUPPORTED, ...})

    def auth_headers(self): ...
    def quote_flow(self, request):           # written once, runs sync and async
        resp = yield HttpRequest("POST", "/rates", Operation.QUOTE, json_body=..., mutating=False)
        return ...                           # build a QuoteResult
    def purchase_flow(self, request, quote, *, idempotency_key): ...
    def get_purchase_flow(self, ref): ...
```

Sync-only code can subclass `SyncShippingBackend` instead; its `a*` methods are reported as
`AsyncSupport.THREAD_WRAPPER`. Prove conformance in both modes with the reusable suite:

```python
from anyshipping.testing.contracts import ShippingBackendContract, ShippingHarness

class TestAcme(ShippingBackendContract):
    @pytest.fixture
    def harness(self) -> ShippingHarness: ...   # fresh client on deterministic fixtures + call counts
```

Hosts can restrict available backends with an allowlist (`Registry("shipping", allowed=[...])`). Plugins
are installed Python code: treat them as trusted dependencies.

## Django

```python
INSTALLED_APPS = [..., "anyshipping.contrib.django"]      # registers system checks only

SHIPPING_BACKENDS = {
    "default": {"DSN": "fake://default"},
    "sandbox": {
        "DSN": "easypost://warehouse?mode=test",
        "OPTIONS": {"api_key": env("EASYPOST_TEST_API_KEY")},   # env(): your own helper
        "QUOTE_MAX_AGE_SECONDS": 900,
    },
}
TRACKING_BACKENDS = {
    "default": {"DSN": "ship24://observability?mode=live", "ALLOW_LIVE": True,
                "OPTIONS": {"api_key": env("SHIP24_API_KEY"),
                            "webhook_secrets": [env("SHIP24_WEBHOOK_SECRET")]}},
}
ANYSHIPPING_SHIPPING_ALLOWLIST = ["fake", "easypost"]   # optional
```

```python
from anyshipping.contrib.django import get_shipping_client

with get_shipping_client("sandbox") as client:             # sync view / management command
    result = client.quote(request)

async with get_shipping_client("sandbox") as client:       # async view
    result = await client.aquote(request)
```

- Settings are read on every call, with no global cache, so `override_settings` works.
- Each call returns a new client that owns its HTTP resources. Do not share a client across threads or
  event loops.
- Checks `anyshipping.E001`–`E008` validate settings, DSNs, backend names and live authorization. They make
  no network call and never print OPTIONS.

**Django Tasks (Django >= 6.0)**: `anyshipping.contrib.django.tasks` provides two read-only tasks,
`refresh_tracking` and `reconcile_purchase`. They take and return JSON:

```python
from anyshipping.contrib.django.tasks import refresh_tracking
result = refresh_tracking.enqueue("default", tracking_ref.model_dump(mode="json"))
```

Django Tasks gives background execution only:
- configure a production task backend yourself; Django ships no worker;
- it does not schedule periodic refreshes (use your scheduler);
- it does not handle webhooks.

There is intentionally no purchase task. See [ADR 0002](https://github.com/deronnax/django-anyshipping/blob/main/docs/adr/0002-sync-async-and-django-tasks.md).

**Webhooks (Ship24)**: anyshipping authenticates and parses; the view, storage and deduplication stay in
your code. `receive_webhook` checks the `Authorization` header first and never parses an unauthenticated
body:

```python
from django.http import HttpResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from anyshipping import ProviderProtocolError, WebhookAuthenticationError
from anyshipping.contrib.django import get_tracking_client


@csrf_exempt
@require_POST
def ship24_webhook(request):
    with get_tracking_client("default") as client:
        try:
            updates = client.receive_webhook(request.headers, request.body)
        except WebhookAuthenticationError:
            return HttpResponse(status=401)
        except ProviderProtocolError:
            return HttpResponse(status=400)       # log it; Ship24 can resend later
    for update in updates:
        store_tracking_update(update)             # your code: idempotent, see below
    return HttpResponse(status=204)
```

Ship24 expects a 2xx response within 15 seconds and retries failed deliveries up to 20 times. A message can
arrive twice or out of order and carries only new events, so:
- deduplicate on `event_id` (and `message_id`);
- compare event timestamps with the stored ones before changing a status;
- treat `status=None` as "not stated", never as `UNKNOWN`.

During a secret rotation, list both secrets in `webhook_secrets` for 7 days.

## Development and tests

```bash
uv sync --all-extras
uv run ruff check . && uv run ruff format --check . && uv run mypy --strict src
uv run pytest                                  # offline: only loopback sockets allowed
uv run pytest --cov && uv run python scripts/coverage_gates.py
uv run pytest --conformance-raw=reports/raw.json && \
  uv run python scripts/conformance_report.py reports/raw.json --json reports/c.json --markdown reports/c.md
uv build && uvx twine check dist/*
```

How the test suite is set up:
- **Network guard:** `pytest-socket` permits only loopback connections, which asyncio needs for its
  event-loop socket pair. Every other host is blocked, and `tests/unit/test_network_guard.py` proves it.
- **Markers:** `unit`, `contract`, `provider`, `integration`, `sandbox`, `django`.
- **Sandbox tests** are excluded by default and are not part of CI. EasyPost test-mode validation needs
  explicit opt-in and a test key: see [docs/providers/easypost.md](https://github.com/deronnax/django-anyshipping/blob/main/docs/providers/easypost.md#sandbox-validation-opt-in-test-mode-only).
- **Fixtures** are synthetic, documented-shape JSON in `tests/fixtures/`, with no real persons or traffic.
- **CI** (`.github/workflows/ci.yml`) covers:
  - ruff and mypy;
  - core tests on Python 3.12–3.15 without extras;
  - one job per extra;
  - Django 5.2, 6.0 and 6.1;
  - macOS and Windows;
  - lowest-direct and highest dependency resolution;
  - wheel and sdist build, then install-and-smoke outside the checkout;
  - `pip-audit`;
  - coverage gates and the conformance report.

## Known limitations

- **Limited live validation.** EasyPost was validated against its test mode on 2026-12-11 (quote, purchase,
  reconciliation and refund, domestic and international). Shippo and Ship24 are tested against synthetic
  fixtures only. Open questions are listed per provider (e.g. EasyPost rate limits and fee semantics).
- **Shippo is experimental** and lacks customs. Its ambiguous purchases need manual review because no
  verified lookup exists.
- **Not implemented in v0.1:**
  - multi-parcel purchases;
  - pickups, returns, address validation, insurance, proof of delivery;
  - outbound webhooks, and inbound webhooks other than Ship24 tracking events;
  - tracker registration;
  - document download for built-in adapters;
  - tax identifiers;
  - FX conversion.
- **Country codes:** only the 249 officially assigned ISO 3166-1 alpha-2 codes are accepted, so `XK` is
  rejected. Currency codes use an ISO 4217 snapshot (2026-12-09).
- **Charges:** `charged` stays `None` unless a provider reports it reliably; EasyPost and Shippo do not here.
  Taxes and duties are never inferred.

## Responsibilities, compliance and privacy

The host application owns:
- user authorization and the legality of each shipment;
- customs, sanctions, export-control and dangerous-goods compliance;
- billing, persistence and idempotency records, orchestration and scheduling;
- operational review.

A quote is not a legal clearance, and unknown eligibility is not approval. anyshipping never fabricates
contact details, customs data or addresses, and never selects a provider to get around mandatory
requirements.

Only the fields each provider needs are sent. Using a real provider requires proper authorization and
data-protection arrangements with that provider. Label URLs are private: do not expose them to unrelated
users. This library is not compliance advice.

## Releases

See the [changelog](https://github.com/deronnax/django-anyshipping/blob/main/CHANGELOG.md) and the
[release process](https://github.com/deronnax/django-anyshipping/blob/main/docs/releasing.md).

## License

MIT (see `LICENSE`). Not affiliated with EasyPost, Shippo, Ship24 or Karrio.
