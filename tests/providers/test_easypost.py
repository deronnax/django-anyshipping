from __future__ import annotations

import base64
from decimal import Decimal
from typing import Any

import pytest

from tests.conftest import FrozenClock, require_optional

require_optional("httpx")

import httpx  # noqa: E402

from anyshipping import (  # noqa: E402
    Address,
    CustomsNotApplicable,
    DocumentType,
    InvalidRequest,
    Operation,
    OperationOutcomeUnknown,
    Parcel,
    ProviderAuthenticationError,
    ProviderPermissionError,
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
)
from anyshipping._adapter import grams_to_ounces, mm_to_inches  # noqa: E402
from anyshipping.testing.contracts import call  # noqa: E402
from anyshipping.testing.data import domestic_request, international_request  # noqa: E402
from tests.contracts.harnesses import easypost_router  # noqa: E402
from tests.support.http_mock import Route, Router, fx  # noqa: E402

pytestmark = pytest.mark.provider
MODES = pytest.mark.parametrize("mode", ["sync", "async"])
KEY = "EZTKsynthetic000"


def client(
    router: Router, dsn: str = "easypost://warehouse?mode=test", **kw: Any
) -> ShippingClient:
    sync, asyncc = router.clients()
    return ShippingClient.from_dsn(
        dsn,
        options={"api_key": KEY},
        http_client=sync,
        async_http_client=asyncc,
        clock=FrozenClock(),
        **kw,
    )


@MODES
async def test_quote_request_shape_and_mapping(mode: str) -> None:
    router = easypost_router()
    c = client(router)
    req = international_request()
    result = await call(c, mode, "quote", req)
    sent = router.requests[0]
    assert sent.method == "POST" and sent.url.path == "/v2/shipments"
    assert sent.headers["authorization"] == "Basic " + base64.b64encode(f"{KEY}:".encode()).decode()
    body = router.json_body(0)["shipment"]
    assert not any(k.startswith("verify") for k in body["to_address"])
    assert body["to_address"] == {
        "name": "合成 受取人",
        "street1": "架空町1-2-3",
        "country": "JP",
        "city": "東京都",
        "zip": "100-0000",
    }
    assert body["from_address"]["street2"] == "Suite 0" and body["from_address"]["state"] == "CA"
    assert body["parcel"] == {"weight": "30.0", "length": "9.9", "width": "7.1", "height": "2.4"}
    item = body["customs_info"]["customs_items"][0]
    assert item["value"] == "25.00" and item["quantity"] == 2 and item["currency"] == "USD"
    assert item["weight"] == "14.2" and item["hs_tariff_number"] == "6109.10"
    assert body["customs_info"]["customs_certify"] is True
    assert body["reference"] == "order-0002"
    assert result.outcome is QuoteOutcome.QUOTED
    q = result.quotes[0]
    assert q.total.amount == Decimal("7.58") and q.total.currency == "USD"
    assert q.upstream_context == {"shipment_id": "shp_synthetic_1", "rate_id": "rate_synthetic_1"}
    assert q.carrier == "USPS" and q.service == "GroundAdvantage"
    assert q.estimated_delivery is not None and q.estimated_delivery.max_days == 3
    assert str(q.estimated_delivery.estimated_date) == "2026-01-08"
    assert q.expires_at is None and q.charges == ()
    assert result.quotes[1].estimated_delivery.guaranteed is True  # type: ignore[union-attr]


def test_unit_conversion_never_under_declares() -> None:
    assert grams_to_ounces(850) == Decimal("30.0")
    assert grams_to_ounces(1) == Decimal("0.1")
    assert grams_to_ounces(2835) == Decimal("100.1")  # 100.0026... rounds up
    assert mm_to_inches(254) == Decimal("10.0")
    assert mm_to_inches(255) == Decimal("10.1")


@MODES
async def test_partial_and_no_rates(mode: str) -> None:
    r = Router(
        [Route("POST", "/v2/shipments", Operation.QUOTE, fx("easypost", "shipment_create_partial"))]
    )
    result = await call(client(r), mode, "quote", international_request())
    assert result.outcome is QuoteOutcome.PARTIAL
    assert result.diagnostics[0].code == "rate_error" and "FedEx" in result.diagnostics[0].message
    r = Router(
        [
            Route(
                "POST", "/v2/shipments", Operation.QUOTE, fx("easypost", "shipment_create_no_rates")
            )
        ]
    )
    result = await call(client(r), mode, "quote", international_request())
    assert result.outcome is QuoteOutcome.NO_SERVICE


@MODES
async def test_unparseable_rate_is_reported_not_invented(mode: str) -> None:
    from tests.support.http_mock import load_fixture

    body = load_fixture("easypost", "shipment_create")["body"]
    body["rates"][1]["rate"] = None
    r = Router(
        [
            Route(
                "POST",
                "/v2/shipments",
                Operation.QUOTE,
                fx("easypost", "shipment_create", body=body),
            )
        ]
    )
    result = await call(client(r), mode, "quote", international_request())
    assert result.outcome is QuoteOutcome.PARTIAL and len(result.quotes) == 1
    assert result.diagnostics[0].code == "unparseable_rate"


@MODES
async def test_environment_mismatch_fails_closed(mode: str) -> None:
    r = Router(
        [
            Route(
                "POST",
                "/v2/shipments",
                Operation.QUOTE,
                fx("easypost", "shipment_create_production_mode"),
            )
        ]
    )
    with pytest.raises(ProviderProtocolError) as info:
        await call(client(r), mode, "quote", international_request())
    assert info.value.code == "environment_mismatch"


@MODES
@pytest.mark.parametrize(
    ("fixture", "exc", "code"),
    [
        ("error_422", ProviderRejectedRequest, "SHIPMENT.INVALID_PARAMS"),
        ("error_403_apikey_inactive", ProviderAuthenticationError, "APIKEY.INACTIVE"),
        ("error_422_address_verify", ProviderRejectedRequest, "ADDRESS.VERIFY.FAILURE"),
        ("error_in_success_envelope", ProviderRejectedRequest, "SYNTHETIC.ERROR"),
    ],
)
async def test_error_mapping(mode: str, fixture: str, exc: type[Exception], code: str) -> None:
    r = Router([Route("POST", "/v2/shipments", Operation.QUOTE, fx("easypost", fixture))])
    with pytest.raises(exc) as info:
        await call(client(r), mode, "quote", international_request())
    err = info.value
    assert err.code == code  # type: ignore[attr-defined]
    assert KEY not in str(err) and "Synthetic" not in str(err)
    if fixture == "error_422":
        issues = err.issues  # type: ignore[attr-defined]
        assert [i.field_path for i in issues] == [None, "to_address.zip", None]
        assert issues[2].message == "Synthetic plain string error"
    if fixture == "error_422_address_verify":
        issues = err.issues  # type: ignore[attr-defined]
        assert [(i.code, i.field_path) for i in issues] == [
            ("ADDRESS.VERIFY.FAILURE", None),
            ("E.ADDRESS.NOT_FOUND", "address"),
        ]


@MODES
@pytest.mark.parametrize(
    ("status", "exc"),
    [
        (402, ProviderPermissionError),
        (403, ProviderPermissionError),
        (429, ProviderRateLimited),
        (404, ProviderRejectedRequest),
    ],
)
async def test_status_mapping_with_non_json_body(
    mode: str, status: int, exc: type[Exception]
) -> None:
    r = Router(
        [
            Route(
                "POST",
                "/v2/shipments",
                Operation.QUOTE,
                lambda req: httpx.Response(
                    status, text="<html>oops</html>", headers={"Retry-After": "7"}
                ),
            )
        ]
    )
    with pytest.raises(exc) as info:
        await call(client(r), mode, "quote", international_request())
    if status == 429:
        assert info.value.retry_after == 7  # type: ignore[attr-defined]


async def test_request_validation_before_any_call() -> None:
    r = easypost_router()
    c = client(r)
    with pytest.raises(InvalidRequest) as info:
        c.quote(international_request().model_copy(update={"customs": None}))
    assert info.value.code == "customs_declaration_required"
    req = domestic_request()
    three_lines = req.model_copy(
        update={
            "recipient": req.recipient.model_copy(
                update={"address": Address(country_code="FR", lines=("a", "b", "c"))}
            )
        }
    )
    with pytest.raises(InvalidRequest) as info:
        c.quote(three_lines)
    assert info.value.issues[0].field_path == "recipient.address.lines[2]"
    dl = req.model_copy(
        update={
            "sender": req.sender.model_copy(
                update={"address": Address(country_code="FR", lines=("a",), dependent_locality="X")}
            )
        }
    )
    with pytest.raises(InvalidRequest):
        c.quote(dl)
    customs = international_request().customs
    for field in ("incoterm", "invoice_number"):
        bad = international_request().model_copy(
            update={"customs": customs.model_copy(update={field: "X"})}
        )  # type: ignore[union-attr]
        with pytest.raises(InvalidRequest):
            c.quote(bad)
    assert r.requests == []


async def test_domestic_minimal_body() -> None:
    r = easypost_router()
    req = domestic_request(with_dimensions=False).model_copy(
        update={
            "customs": CustomsNotApplicable(),
            "customer_reference": None,
            "parcels": (Parcel(mass_g=500),),
        }
    )
    client(r).quote(req)
    body = router_body = r.json_body(0)["shipment"]
    assert "customs_info" not in body and "reference" not in body
    assert router_body["parcel"] == {"weight": "17.7"}
    assert body["from_address"]["company"] == "Example Shop SAS (synthetic)"


@MODES
async def test_purchase_maps_label_and_tracking(mode: str) -> None:
    router = easypost_router()
    c = client(router)
    req = international_request()
    quote = (await call(c, mode, "quote", req)).quotes[0]
    p = await call(c, mode, "purchase", req, quote, idempotency_key="intent-0001")
    buy = router.requests[1]
    assert buy.url.path == "/v2/shipments/shp_synthetic_1/buy"
    assert router.json_body(1) == {"rate": {"id": "rate_synthetic_1"}}
    assert "idempotency-key" not in buy.headers  # not documented by EasyPost: not sent
    assert p.status is PurchaseStatus.PURCHASED
    assert p.ref == ProviderRef(
        provider="easypost",
        account="warehouse",
        environment="test",
        resource="shipment",
        external_id="shp_synthetic_1",
    )
    label = p.documents[0]
    assert label.type is DocumentType.LABEL and label.media_type == "image/png"
    assert label.locator is not None and label.content is None
    assert "files.example.invalid" not in repr(p)
    assert p.tracking[0].tracking_number == "9400100000000000000001"
    assert p.tracking[0].tracker_id == "trk_synthetic_1" and p.tracking[0].carrier == "USPS"
    assert p.charged is None


@MODES
async def test_purchase_rate_mismatch_needs_review(mode: str) -> None:
    from tests.support.http_mock import load_fixture

    body = load_fixture("easypost", "shipment_buy")["body"]
    body["selected_rate"] = {**body["selected_rate"], "id": "rate_other"}
    r = easypost_router()
    r.routes[1] = Route(
        "POST",
        r"/v2/shipments/[^/]+/buy",
        Operation.PURCHASE,
        fx("easypost", "shipment_buy", body=body),
    )
    c = client(r)
    req = international_request()
    p = await call(c, mode, "purchase", req, c.quote(req).quotes[0], idempotency_key="intent-0001")
    assert p.status is PurchaseStatus.UNKNOWN_OUTCOME
    assert {w.code for w in p.warnings} == {"selected_rate_mismatch"}


@MODES
@pytest.mark.parametrize("failure", ["timeout", 502])
async def test_ambiguous_purchase_is_not_retried(mode: str, failure: Any) -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        if failure == "timeout":
            raise httpx.ReadTimeout("t")
        return httpx.Response(failure)

    r = easypost_router()
    r.routes[1] = Route("POST", r"/v2/shipments/[^/]+/buy", Operation.PURCHASE, boom)
    c = client(r)
    req = international_request()
    quote = c.quote(req).quotes[0]
    with pytest.raises(PurchaseOutcomeUnknown) as info:
        await call(c, mode, "purchase", req, quote, idempotency_key="intent-0001")
    assert info.value.reconciliation_ref is not None
    assert info.value.reconciliation_ref.external_id == "shp_synthetic_1"
    assert r.calls[Operation.PURCHASE] == 1
    reconciled = await call(c, mode, "get_purchase", info.value.reconciliation_ref)
    assert reconciled.status is PurchaseStatus.PURCHASED


@MODES
async def test_purchase_rejection_is_definitive(mode: str) -> None:
    r = easypost_router()
    r.routes[1] = Route(
        "POST",
        r"/v2/shipments/[^/]+/buy",
        Operation.PURCHASE,
        fx("easypost", "error_422", status=402),
    )
    c = client(r)
    req = international_request()
    with pytest.raises(ProviderPermissionError):
        await call(c, mode, "purchase", req, c.quote(req).quotes[0], idempotency_key="intent-0001")


@MODES
async def test_get_purchase_without_label_is_unknown(mode: str) -> None:
    r = Router(
        [
            Route(
                "GET",
                r"/v2/shipments/[^/]+",
                Operation.GET_PURCHASE,
                fx("easypost", "shipment_retrieve_unpurchased"),
            )
        ]
    )
    ref = ProviderRef(
        provider="easypost",
        account="warehouse",
        environment="test",
        resource="shipment",
        external_id="shp_synthetic_1",
    )
    p = await call(client(r), mode, "get_purchase", ref)
    assert p.status is PurchaseStatus.UNKNOWN_OUTCOME and p.reconciliation_ref == ref
    assert p.warnings[0].code == "no_label_present"
    other = ref.model_copy(update={"external_id": "shp_other"})
    with pytest.raises(ProviderProtocolError):
        await call(client(r), mode, "get_purchase", other)
    with pytest.raises(InvalidRequest):
        await call(client(r), mode, "get_purchase", ref.model_copy(update={"resource": "rate"}))


@MODES
async def test_get_purchase_is_a_retried_safe_read(mode: str) -> None:
    r = Router(
        [
            Route(
                "GET",
                r"/v2/shipments/[^/]+",
                Operation.GET_PURCHASE,
                [lambda req: httpx.Response(503), fx("easypost", "shipment_retrieve")],
            )
        ]
    )
    sync, asyncc = r.clients()
    c = ShippingClient.from_dsn(
        "easypost://warehouse",
        options={"api_key": KEY, "max_read_attempts": 2},
        http_client=sync,
        async_http_client=asyncc,
    )
    c.backend._sync_transport()._sleep = lambda s: None  # type: ignore[attr-defined]

    async def no_sleep(s: float) -> None:
        return None

    c.backend._async_transport()._sleep = no_sleep  # type: ignore[attr-defined]
    ref = ProviderRef(
        provider="easypost",
        account="warehouse",
        environment="test",
        resource="shipment",
        external_id="shp_synthetic_1",
    )
    assert (await call(c, mode, "get_purchase", ref)).status is PurchaseStatus.PURCHASED
    assert r.calls[Operation.GET_PURCHASE] == 2


@MODES
async def test_refund(mode: str) -> None:
    r = easypost_router()
    ref = ProviderRef(
        provider="easypost",
        account="warehouse",
        environment="test",
        resource="shipment",
        external_id="shp_synthetic_1",
    )
    result = await call(client(r), mode, "refund", ref, idempotency_key="refund-0001")
    assert result.status is RefundStatus.PENDING and result.provider_status == "submitted"
    assert r.requests[0].url.path == "/v2/shipments/shp_synthetic_1/refund"
    r.routes[2] = Route(
        "POST", r"/v2/shipments/[^/]+/refund", Operation.REFUND, lambda req: httpx.Response(504)
    )
    with pytest.raises(OperationOutcomeUnknown) as info:
        await call(client(r), mode, "refund", ref, idempotency_key="refund-0001")
    assert info.value.reconciliation_ref == ref
    with pytest.raises(InvalidRequest):
        await call(
            client(r),
            mode,
            "refund",
            ref.model_copy(update={"resource": "x"}),
            idempotency_key="refund-0001",
        )


async def test_missing_upstream_context() -> None:
    r = easypost_router()
    c = client(r)
    req = international_request()
    quote = c.quote(req).quotes[0].model_copy(update={"upstream_context": {}})
    with pytest.raises(QuoteMismatch):
        c.purchase(req, quote, idempotency_key="intent-0001")


async def test_settings_validation_and_secret_handling() -> None:
    from anyshipping import ConfigurationError

    with pytest.raises(ConfigurationError) as info:
        ShippingClient.from_dsn("easypost://warehouse")
    assert "api_key" in str(info.value)
    c = ShippingClient.from_dsn("easypost://warehouse", secret_resolver=lambda s, a, n: KEY)
    assert KEY not in repr(c.backend.settings) and KEY not in repr(c)
    c.close()
