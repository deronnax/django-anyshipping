# Changelog

All notable changes are listed here. Versions follow [PEP 440](https://peps.python.org/pep-0440/).
The project is pre-alpha: public APIs may change between releases.

## Unreleased

## 0.1.0a1 (2026-12-11)

First public alpha release.

### Added

- Typed domain models: Pydantic v2, `Decimal` money, grams and millimetres, ISO country and currency codes.
- DSN-configured shipping and tracking accounts, with entry-point plugin registries and allowlists.
- Sync and native async facades (`quote`/`aquote`, `purchase`/`apurchase`, `get_status`/`aget_status`, …)
  with quote binding, expiry, idempotency keys and live-mode authorization.
- Backends:
  - `fake` shipping and tracking;
  - `easypost`, validated against EasyPost test mode;
  - `shippo`, experimental and fixture-only;
  - `ship24` tracking, read-only, plus authenticated inbound webhooks.
- Karrio migration converters (`anyshipping.compat.karrio`).
- Optional Django integration: settings, system checks, Django 6 Tasks for tracking refresh and purchase
  reconciliation.
- Public conformance suite for plugin authors (`anyshipping.testing.contracts`).
