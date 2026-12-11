"""Opt-in validation of the EasyPost adapter against EasyPost **test mode**.

Never runs by default or in CI. Running it needs:
- an explicit approval: ``ANYSHIPPING_SANDBOX_APPROVED=1``;
- a **test** API key that you created yourself: ``EASYPOST_TEST_API_KEY=EZTK...``. Any other key
  prefix aborts collection before a single request is sent.

    ANYSHIPPING_SANDBOX_APPROVED=1 uv run pytest -m sandbox tests/integration -v

Test-mode labels are not charged and every label bought here is refunded. Only the EasyPost API
host is reachable; every other host stays blocked by pytest-socket.

USPS verifies addresses at purchase time, even in test mode, so the US street addresses are the
ones EasyPost publishes for exactly this purpose in its official client-library test fixtures
(``EasyPost/examples``, ``fixtures/client-library-fixtures.json``: ``ca_address_1`` without its unit
and ``ca_address_2``). Names, phones (555-01xx) and mailboxes (``example.com``) are synthetic. No
real person's details are used.

Structural observations (no keys, addresses or document URLs) are written to
``reports/sandbox/easypost-observations.json`` to settle the open items listed in
``docs/providers/easypost.md``.
"""

from __future__ import annotations

import json
import os
import re
import uuid
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import require_optional

APPROVED = os.environ.get("ANYSHIPPING_SANDBOX_APPROVED") == "1"
KEY = os.environ.get("EASYPOST_TEST_API_KEY", "")
if not (APPROVED and KEY):
    pytest.skip(
        "EasyPost sandbox: set ANYSHIPPING_SANDBOX_APPROVED=1 and EASYPOST_TEST_API_KEY",
        allow_module_level=True,
    )
if not KEY.startswith("EZTK"):
    # The value is never printed. Production keys must never reach this module.
    raise RuntimeError("EASYPOST_TEST_API_KEY is not an EasyPost test key (EZTK...); aborting")

require_optional("httpx")

import httpx  # noqa: E402

from anyshipping import (  # noqa: E402
    Address,
    CustomsDeclaration,
    DocumentType,
    Environment,
    Party,
    ProviderAuthenticationError,
    ProviderProtocolError,
    PurchaseStatus,
    QuoteOutcome,
    RateQuote,
    RefundStatus,
    ShipmentRequest,
    ShippingClient,
)
from anyshipping.testing.contracts import Mode, assert_domain_types, call  # noqa: E402
from anyshipping.testing.data import domestic_request, international_request  # noqa: E402

API_HOST = "api.easypost.com"
pytestmark = [
    pytest.mark.sandbox,
    pytest.mark.allow_hosts(["127.0.0.1", "::1", API_HOST]),
]

SENDER = Party(
    name="Sandbox Sender (synthetic)",
    organization="anyshipping sandbox",
    phone="415-555-0100",
    email="sender@example.com",
    address=Address(
        country_code="US",
        lines=("388 Townsend St",),
        city="San Francisco",
        administrative_area="CA",
        postal_code="94107",
    ),
)
RECIPIENT_US = Party(
    name="Sandbox Recipient (synthetic)",
    phone="310-555-0100",
    email="recipient@example.com",
    address=Address(
        country_code="US",
        lines=("179 N Harbor Dr",),
        city="Redondo Beach",
        administrative_area="CA",
        postal_code="90277",
    ),
)
RECIPIENT_CA = Party(
    name="Sandbox Recipient CA (synthetic)",
    phone="416-555-0100",
    email="recipient-ca@example.com",
    address=Address(
        country_code="CA",
        lines=("300 Fictive Road",),
        city="Toronto",
        administrative_area="ON",
        postal_code="M5H 2N2",
    ),
)

OBSERVATIONS: list[dict[str, Any]] = []
_ID = re.compile(r"/(shp|rate|rfnd|trk|adr|prcl|cstinfo|cstitem)_[A-Za-z0-9]+")
_KEPT_HEADERS = ("x-ep-request-uuid", "x-request-id", "retry-after", "x-ratelimit-limit")


def _observe(response: httpx.Response) -> None:
    """Keep structure only: never keys, addresses, names or document URLs."""
    entry: dict[str, Any] = {
        "method": response.request.method,
        "path": _ID.sub(lambda m: f"/{m.group(1)}_<id>", response.request.url.path),
        "status": response.status_code,
        "headers_present": sorted(h for h in _KEPT_HEADERS if h in response.headers),
    }
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        entry["mode"] = body.get("mode")
        entry["refund_status"] = body.get("refund_status")
        entry["rates"] = sorted(
            {f"{r.get('carrier')}/{r.get('service')}" for r in body.get("rates") or []}
        )
        entry["messages"] = [
            {k: m.get(k) for k in ("carrier", "type", "message")}
            for m in body.get("messages") or []
            if isinstance(m, dict)
        ]
        entry["forms"] = [
            {"form_type": f.get("form_type"), "keys": sorted(f)}
            for f in body.get("forms") or []
            if isinstance(f, dict)
        ]
        entry["fees"] = [
            {k: f.get(k) for k in ("type", "amount", "charged", "refunded")}
            for f in body.get("fees") or []
            if isinstance(f, dict)
        ]
        customs = body.get("customs_info")
        if isinstance(customs, dict):
            entry["customs_items"] = [
                {k: i.get(k) for k in ("quantity", "value", "weight", "currency")}
                for i in customs.get("customs_items") or []
                if isinstance(i, dict)
            ]
        error = body.get("error")
        if isinstance(error, dict):
            entry["error"] = {"code": error.get("code"), "errors": error.get("errors")}
    OBSERVATIONS.append(entry)


def _sync_observe(response: httpx.Response) -> None:
    response.read()
    _observe(response)


async def _async_observe(response: httpx.Response) -> None:
    await response.aread()
    _observe(response)


@pytest.fixture(scope="module", autouse=True)
def _write_observations() -> Iterator[None]:
    yield
    out = Path("reports/sandbox/easypost-observations.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(OBSERVATIONS, indent=2, default=str) + "\n", encoding="utf-8")


@pytest.fixture
def http() -> Iterator[httpx.Client]:
    """Observed sync client, owned (and closed) by the test, not by anyshipping."""
    with httpx.Client(event_hooks={"response": [_sync_observe]}) as client:
        yield client


def make_client(
    http_client: httpx.Client | None = None,
    async_http_client: httpx.AsyncClient | None = None,
    *,
    dsn: str = "easypost://sandbox?mode=test",
    key: str = KEY,
    allow_live: bool = False,
) -> ShippingClient:
    return ShippingClient.from_dsn(
        dsn,
        options={"api_key": key},
        allow_live=allow_live,
        http_client=http_client,
        async_http_client=async_http_client,
    )


def _intent() -> str:
    return f"sandbox-{uuid.uuid4().hex}"


def _select_usps(quotes: tuple[RateQuote, ...]) -> RateQuote:
    """Explicit, reproducible selection: the cheapest USPS quote."""
    usps = [q for q in quotes if (q.carrier or "").upper() == "USPS"]
    assert usps, f"no USPS quote; carriers offered: {sorted({q.carrier or '?' for q in quotes})}"
    return min(usps, key=lambda q: (q.total.amount, q.service or ""))


async def _quote_buy_refund(client: ShippingClient, mode: Mode, request: ShipmentRequest) -> None:
    result = await call(client, mode, "quote", request)
    assert result.outcome in (QuoteOutcome.QUOTED, QuoteOutcome.PARTIAL), result.diagnostics
    for q in result.quotes:
        assert q.environment is Environment.TEST
        assert q.request_fingerprint == request.fingerprint()
    assert_domain_types(result)

    quote = _select_usps(result.quotes)
    purchase = await call(client, mode, "purchase", request, quote, idempotency_key=_intent())
    assert purchase.status is PurchaseStatus.PURCHASED, purchase.warnings
    assert any(d.type is DocumentType.LABEL for d in purchase.documents)
    assert purchase.tracking, "a test-mode label should carry a tracking code"
    assert_domain_types(purchase)

    again = await call(client, mode, "get_purchase", purchase.ref)
    assert again.status is PurchaseStatus.PURCHASED
    assert [t.tracking_number for t in again.tracking] == [
        t.tracking_number for t in purchase.tracking
    ]

    refund = await call(client, mode, "refund", purchase.ref, idempotency_key=_intent())
    assert refund.status in (RefundStatus.PENDING, RefundStatus.APPROVED, RefundStatus.REQUESTED)
    assert_domain_types(refund)


def domestic() -> ShipmentRequest:
    return domestic_request(sender=SENDER, recipient=RECIPIENT_US)


async def test_domestic_sync(http: httpx.Client) -> None:
    with make_client(http) as client:
        await _quote_buy_refund(client, "sync", domestic())


async def test_domestic_native_async() -> None:
    async with (
        httpx.AsyncClient(event_hooks={"response": [_async_observe]}) as ahttp,
        make_client(async_http_client=ahttp) as client,
    ):
        await _quote_buy_refund(client, "async", domestic())


async def test_international_with_customs(http: httpx.Client) -> None:
    """Also records how EasyPost echoes customs line values (open item 1) and forms (item 2)."""
    request = international_request(sender=SENDER, recipient=RECIPIENT_CA)
    start = len(OBSERVATIONS)
    with make_client(http) as client:
        await _quote_buy_refund(client, "sync", request)
    assert isinstance(request.customs, CustomsDeclaration)
    item = request.customs.items[0]
    echoed = [o for o in OBSERVATIONS[start:] if o.get("customs_items")]
    assert echoed, "EasyPost did not echo customs_info"
    first = echoed[0]["customs_items"][0]
    assert Decimal(str(first["value"])) == item.unit_value.amount * item.quantity
    assert first["quantity"] == item.quantity


def test_test_key_behind_live_dsn_is_refused(http: httpx.Client) -> None:
    """The response mode guard must catch a test key configured as live (no charge possible)."""
    with (
        make_client(http, dsn="easypost://sandbox?mode=live", allow_live=True) as client,
        pytest.raises(ProviderProtocolError) as info,
    ):
        client.quote(domestic())
    assert info.value.code == "environment_mismatch"


def test_invalid_key_maps_to_authentication_error(http: httpx.Client) -> None:
    with (
        make_client(http, key="EZTK" + "0" * 32) as client,
        pytest.raises(ProviderAuthenticationError),
    ):
        client.quote(domestic())
