# ADR 0001 — Provider abstraction: build vs reuse

- Status: accepted
- Date: 2026-12-09 (research), 2026-12-10 (decision recorded)
- Deciders: project owner; drafted by Claude Code

## Context

We need a small, typed, provider-independent Python library for ordinary parcel shipping: DSN-configured
accounts, quotes, **explicit** quote selection, purchase, documents, status, and an independent tracking
provider, with an optional thin Django integration (anymail + dj-database-url, applied to shipping).

Two existing projects cover parts of this problem and were examined first: Karrio and Shipzil.

## Findings

### Karrio (`karrio` on PyPI, github.com/karrioapi/karrio)

Read on 2026-12-09/10: the repository page, the SDK README (`modules/sdk/README.md`), the carrier integration
guide (`CARRIER_INTEGRATION_GUIDE.md`) and the published wheels `karrio 2026.1.33` and
`karrio.easypost 2026.1.33` (inspected, not installed into the project).

- **Maintenance: archived.** The repository was archived on 2026-11-23. The README states that maintenance is
  suspended, "there will be no new releases or security patches", and points self-hosters to the final
  release 2026.1.33.
- **Licence:** the wheel metadata declares `LGPL-3.0`. The repository README splits licensing between
  LGPL-3.0 (server, SDK, community plugins and `/modules/*`) and a separate "Karrio Enterprise License" for
  `/ee`. The SDK README carries an Apache-2.0 badge, which contradicts the root README. This is unresolved.
- **Shape:** the fluent API is `karrio.Rating.fetch(req).from_(gateway).parse()` and
  `karrio.Shipment.create(req)`. Carriers are separate distributions discovered through the `karrio.plugins`
  entry point group. Models are attrs/jstruct with `float` amounts and weights. `Shipment.create(service=…)`
  selects a rate by service and buys it in one call.
- **Dependencies:** lxml, Pillow, PyPDF2, python-barcode, py-soap, loguru, phonenumbers, xmltodict, toml and
  others. This is far beyond what an HTTP JSON adapter needs.
- **EasyPost connector** (`karrio.easypost`): `POST /shipments`, then `POST /shipments/{id}/buy` with body
  `{"rate": {"id": …}, "insurance": …}`, using HTTP Basic auth with the API key. We used this connector as
  corroborating evidence for EasyPost semantics. No code was copied.

### Shipzil (`shipzil` on PyPI, github.com/sameerkumar18/shipzil)

- Single release 0.1.0 (2026-09-19), "Development Status :: 3 - Alpha", MIT, zero runtime dependencies,
  strict mypy.
- Providers: Shippo, ShipStation v1/v2 and Easyship. No EasyPost.
- API conveniences such as `quote.cheapest` / `quote.fastest`, plus multi-parcel "FANOUT" into per-parcel
  purchases. Both conflict with our constraints: no purchase driven by rate sorting, and no silent split of
  one purchase into several paid ones.
- The project owner later asked to disregard Shipzil and to take inspiration from Karrio instead.

### Package name

`anyshipping` and `django-anyshipping` returned HTTP 404 on PyPI on 2026-12-09, so neither is taken. The
name was provisional until it was confirmed on 2026-12-11 for the first release (`0.1.0a1`).

## Decision

**Build an independent core and our own adapters. Do not wrap Karrio or Shipzil. Mirror Karrio's public
vocabulary and provide migration helpers.**

1. Do not depend on Karrio. It is archived with no security patches, its licensing is ambiguous, it is
   LGPL, and it has a heavy native dependency stack and float money. Wrapping it would inherit an
   unmaintained supply chain.
2. Do not depend on Shipzil. It is alpha with a single release, does not cover EasyPost, and its API
   encourages behaviours we must forbid.
3. Write our own core with Pydantic v2 models (Decimal money, g/mm units, tri-state knowledge), typed errors,
   strict DSN parsing and an entry-point registry. The groups are `anyshipping.shipping_backends` and
   `anyshipping.tracking_backends`, the same mechanism as Karrio's `karrio.plugins`.
4. Write raw HTTPX adapters (EasyPost, Ship24, experimental Shippo) as sans-I/O flows driven by sync and
   async transports (see ADR 0002). The official EasyPost SDK (MIT, v10.9.1) is based on `requests` and
   would leak its own object types. Our API surface per provider is narrow (3 to 4 endpoints).
5. Make Karrio migration a first-class goal, since Karrio users are an expected audience:
   - status vocabulary superset of Karrio's `TrackingStatus`;
   - `anyshipping.compat.karrio` converts Karrio-shaped dicts both ways, and fails on lossy fields instead
     of dropping them;
   - `select_quote(service=…)` replaces `Shipment.create(service=…)` explicitly;
   - `docs/migrating-from-karrio.md`.

## Consequences

- We maintain each adapter ourselves. Every adapter documents its API version, sources and unverified
  assumptions in `docs/providers/`.
- Coverage is deliberately narrow: EasyPost (fixture-tested), Shippo (experimental, fixture-only) and
  Ship24 (read-only tracking). Karrio's carrier breadth is not reproduced.
- The abstraction was validated against two differently shaped purchase APIs. EasyPost buys a rate on a
  shipment; Shippo creates a separate, possibly asynchronous transaction. This drove `ProviderRef.resource`,
  `upstream_context`, `PENDING` and `reconciliation_ref`.
- **Alternative left open:** a `karrio` backend that talks to a still-running self-hosted Karrio *server* REST
  API. It could ease gradual migration but is out of v0.1 scope.
