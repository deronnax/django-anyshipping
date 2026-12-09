from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest

from tests.conftest import FrozenClock, require_optional

require_optional("httpx")

import httpx  # noqa: E402

from anyshipping import (  # noqa: E402
    Address,
    InvalidRequest,
    Operation,
    ProviderAuthenticationError,
    ProviderProtocolError,
    ProviderRateLimited,
    ProviderRef,
    ProviderRejectedRequest,
    PurchaseOutcomeUnknown,
    PurchaseStatus,
    QuoteMismatch,
    QuoteOutcome,
    RefundStatus,
    ShippingClient,
    UnsupportedOperation,
)
from anyshipping.backends.shippo import SHIPPO_API_VERSION, ShippoBackend  # noqa: E402
from anyshipping.testing.contracts import call  # noqa: E402
from anyshipping.testing.data import domestic_request, international_request  # noqa: E402
from tests.contracts.harnesses import shippo_router  # noqa: E402
from tests.support.http_mock import Route, Router, fx, load_fixture  # noqa: E402

pytestmark = pytest.mark.provider
MODES = pytest.mark.parametrize("mode", ["sync", "async"])
TOKEN = "shippo_test_synthetic"


def client(router: Router) -> ShippingClient:
    sync, asyncc = router.clients()
    return ShippingClient.from_dsn(
        "shippo://shop?mode=test",
        options={"api_token": TOKEN},
        http_client=sync,
        async_http_client=asyncc,
        clock=FrozenClock(),
    )


def test_marked_experimental() -> None:
    assert ShippoBackend.experimental is True


@MODES
async def test_quote_shape_and_mapping(mode: str) -> None:
    r = shippo_router()
    result = await call(client(r), mode, "quote", domestic_request())
    sent = r.requests[0]
    assert (
        sent.url.path == "/shipments/" and sent.headers["authorization"] == f"ShippoToken {TOKEN}"
    )
    assert sent.headers["shippo-api-version"] == SHIPPO_API_VERSION
    body = r.json_body(0)
    assert body["parcels"] == [
        {
            "length": "300",
            "width": "200",
            "height": "100",
            "distance_unit": "mm",
            "weight": "1200",
            "mass_unit": "g",
        }
    ]
    assert body["async"] is False
    assert body["address_from"]["street1"] == "1 rue de l'Exemple"
    assert result.outcome is QuoteOutcome.QUOTED
    q = result.quotes[0]
    assert q.total.amount == Decimal("8.10") and q.service == "Standard"
    assert q.service_code == "synthetic_standard" and q.carrier == "Synthetic Post"
    assert q.upstream_context == {"shipment_id": "shp_shippo_1", "rate_id": "rate_shippo_1"}


async def test_documented_requirements_checked_locally() -> None:
    r = shippo_router()
    c = client(r)
    with pytest.raises(InvalidRequest) as info:
        c.quote(domestic_request(with_dimensions=False))
    assert info.value.code == "dimensions_required"
    with pytest.raises(UnsupportedOperation):
        c.quote(international_request())
    req = domestic_request()
    four = req.model_copy(
        update={
            "recipient": req.recipient.model_copy(
                update={"address": Address(country_code="FR", lines=("a", "b", "c", "d"))}
            )
        }
    )
    with pytest.raises(InvalidRequest):
        c.quote(four)
    assert r.requests == []


@MODES
async def test_shipment_error_and_unexpected_status(mode: str) -> None:
    body = load_fixture("shippo", "shipment_create")["body"]
    for status, exc in (("ERROR", ProviderRejectedRequest), ("QUEUED", ProviderProtocolError)):
        r = Router(
            [
                Route(
                    "POST",
                    "/shipments/",
                    Operation.QUOTE,
                    fx("shippo", "shipment_create", body={**body, "status": status}),
                )
            ]
        )
        with pytest.raises(exc):
            await call(client(r), mode, "quote", domestic_request())
    r = Router(
        [
            Route(
                "POST",
                "/shipments/",
                Operation.QUOTE,
                fx("shippo", "shipment_create", body={**body, "test": False}),
            )
        ]
    )
    with pytest.raises(ProviderProtocolError) as info:
        await call(client(r), mode, "quote", domestic_request())
    assert info.value.code == "environment_mismatch"


@MODES
async def test_purchase_success(mode: str) -> None:
    r = shippo_router()
    c = client(r)
    req = domestic_request()
    quote = (await call(c, mode, "quote", req)).quotes[0]
    p = await call(c, mode, "purchase", req, quote, idempotency_key="intent-0001")
    assert r.json_body(1) == {"rate": "rate_shippo_1", "async": False}
    assert p.status is PurchaseStatus.PURCHASED
    assert p.ref.resource == "transaction" and p.ref.external_id == "tx_shippo_1"
    assert p.documents[0].media_type == "application/pdf"
    assert p.tracking[0].tracking_number == "SYNTH000000001"
    assert p.tracking[0].carrier == "Synthetic Post"


@MODES
@pytest.mark.parametrize(
    ("fixture", "status"),
    [("transaction_queued", PurchaseStatus.PENDING), ("transaction_error", PurchaseStatus.FAILED)],
)
async def test_purchase_pending_and_failed(mode: str, fixture: str, status: PurchaseStatus) -> None:
    r = shippo_router()
    r.routes[1] = Route("POST", "/transactions/", Operation.PURCHASE, fx("shippo", fixture))
    c = client(r)
    req = domestic_request()
    p = await call(c, mode, "purchase", req, c.quote(req).quotes[0], idempotency_key="intent-0001")
    assert p.status is status and p.documents == ()
    assert p.reconciliation_ref == p.ref
    if status is PurchaseStatus.FAILED:
        assert p.warnings[0].code == "synthetic_error"
    else:
        r.routes[2] = Route(
            "GET",
            r"/transactions/[^/]+",
            Operation.GET_PURCHASE,
            fx("shippo", "transaction_success"),
        )
        done = await call(c, mode, "get_purchase", p.reconciliation_ref)
        assert done.status is PurchaseStatus.PURCHASED


@MODES
async def test_transaction_edge_statuses(mode: str) -> None:
    tx = load_fixture("shippo", "transaction_success")["body"]
    ref = ProviderRef(
        provider="shippo",
        account="shop",
        environment="test",
        resource="transaction",
        external_id="tx_shippo_1",
    )
    cases: list[tuple[dict[str, Any], PurchaseStatus, str]] = [
        ({**tx, "label_url": ""}, PurchaseStatus.UNKNOWN_OUTCOME, "no_label_present"),
        (
            {**tx, "status": "REFUNDPENDING"},
            PurchaseStatus.PURCHASED,
            "refund_status_refundpending",
        ),
        (
            {**tx, "status": "SOMETHING_NEW"},
            PurchaseStatus.UNKNOWN_OUTCOME,
            "unknown_transaction_status",
        ),
    ]
    for body, status, code in cases:
        r = Router(
            [
                Route(
                    "GET",
                    r"/transactions/[^/]+",
                    Operation.GET_PURCHASE,
                    fx("shippo", "transaction_success", body=body),
                )
            ]
        )
        p = await call(client(r), mode, "get_purchase", ref)
        assert p.status is status and code in {w.code for w in p.warnings}
    r = Router(
        [
            Route(
                "GET",
                r"/transactions/[^/]+",
                Operation.GET_PURCHASE,
                fx("shippo", "transaction_success", body={**tx, "object_id": "tx_other"}),
            )
        ]
    )
    with pytest.raises(ProviderProtocolError):
        await call(client(r), mode, "get_purchase", ref)
    with pytest.raises(InvalidRequest):
        await call(client(r), mode, "get_purchase", ref.model_copy(update={"resource": "shipment"}))


@MODES
async def test_rate_mismatch_and_ambiguous(mode: str) -> None:
    tx = load_fixture("shippo", "transaction_success")["body"]
    r = shippo_router()
    r.routes[1] = Route(
        "POST",
        "/transactions/",
        Operation.PURCHASE,
        fx("shippo", "transaction_success", body={**tx, "rate": "rate_other"}),
    )
    c = client(r)
    req = domestic_request()
    p = await call(c, mode, "purchase", req, c.quote(req).quotes[0], idempotency_key="intent-0001")
    assert p.status is PurchaseStatus.UNKNOWN_OUTCOME
    r.routes[1] = Route("POST", "/transactions/", Operation.PURCHASE, lambda q: httpx.Response(500))
    with pytest.raises(PurchaseOutcomeUnknown) as info:
        await call(c, mode, "purchase", req, c.quote(req).quotes[0], idempotency_key="intent-0002")
    assert info.value.reconciliation_ref is None  # manual review: no verified lookup by rate


@MODES
@pytest.mark.parametrize(
    ("status", "exc"),
    [
        (401, ProviderAuthenticationError),
        (429, ProviderRateLimited),
        (400, ProviderRejectedRequest),
    ],
)
async def test_error_mapping(mode: str, status: int, exc: type[Exception]) -> None:
    body: Any = (
        {"detail": "Token does not exist"}
        if status == 401
        else {"address_to": ["Synthetic field error"]}
    )
    r = Router(
        [
            Route(
                "POST",
                "/shipments/",
                Operation.QUOTE,
                fx("shippo", "error_401", status=status, body=body),
            )
        ]
    )
    with pytest.raises(exc) as info:
        await call(client(r), mode, "quote", domestic_request())
    assert TOKEN not in str(info.value)
    if status == 400:
        assert info.value.issues[0].field_path == "address_to"  # type: ignore[attr-defined]


@MODES
async def test_refund(mode: str) -> None:
    r = shippo_router()
    ref = ProviderRef(
        provider="shippo",
        account="shop",
        environment="test",
        resource="transaction",
        external_id="tx_shippo_1",
    )
    result = await call(client(r), mode, "refund", ref, idempotency_key="refund-0001")
    assert result.status is RefundStatus.PENDING
    assert r.json_body(0) == {"transaction": "tx_shippo_1", "async": False}
    with pytest.raises(InvalidRequest):
        await call(
            client(r),
            mode,
            "refund",
            ref.model_copy(update={"resource": "shipment"}),
            idempotency_key="refund-0001",
        )
    r.routes[3] = Route("POST", "/refunds/", Operation.REFUND, lambda q: httpx.Response(503))
    from anyshipping import OperationOutcomeUnknown

    with pytest.raises(OperationOutcomeUnknown):
        await call(client(r), mode, "refund", ref, idempotency_key="refund-0001")


async def test_missing_context() -> None:
    c = client(shippo_router())
    req = domestic_request()
    quote = c.quote(req).quotes[0].model_copy(update={"upstream_context": {}})
    with pytest.raises(QuoteMismatch):
        c.purchase(req, quote, idempotency_key="intent-0001")


def test_label_media_types() -> None:
    from anyshipping.backends.shippo import _label_media_type

    assert _label_media_type("PDF_A4") == "application/pdf"
    assert _label_media_type("PNG_2.3x7.5") == "image/png"
    assert _label_media_type("ZPLII") == "application/x-zpl"
    assert _label_media_type("SOMETHING") == "application/octet-stream"
    assert _label_media_type(None) == "application/octet-stream"


async def test_unrepresentable_address_field_rejected() -> None:
    r = shippo_router()
    req = domestic_request()
    bad = req.model_copy(
        update={
            "sender": req.sender.model_copy(
                update={
                    "address": Address(
                        country_code="FR", lines=("a",), dependent_locality="Quartier"
                    )
                }
            )
        }
    )
    with pytest.raises(InvalidRequest) as info:
        client(r).quote(bad)
    assert info.value.issues[0].field_path == "sender.address.dependent_locality"


@MODES
async def test_unparseable_rate_and_missing_estimate(mode: str) -> None:
    body = load_fixture("shippo", "shipment_create")["body"]
    body["rates"][0]["amount"] = "not-a-number"
    del body["rates"][1]["estimated_days"]
    r = Router(
        [Route("POST", "/shipments/", Operation.QUOTE, fx("shippo", "shipment_create", body=body))]
    )
    result = await call(client(r), mode, "quote", domestic_request())
    assert result.outcome is QuoteOutcome.PARTIAL and len(result.quotes) == 1
    assert result.quotes[0].estimated_delivery is None
    assert result.diagnostics[0].code == "unparseable_rate"
    body["rates"] = []
    r = Router(
        [Route("POST", "/shipments/", Operation.QUOTE, fx("shippo", "shipment_create", body=body))]
    )
    assert (
        await call(client(r), mode, "quote", domestic_request())
    ).outcome is QuoteOutcome.NO_SERVICE
