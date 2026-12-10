"""Conformance harnesses for every built-in backend (deterministic, offline)."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping

from anyshipping import (
    Environment,
    Knowledge,
    Operation,
    PurchaseStatus,
    ShippingClient,
    TrackingClient,
    TrackingRef,
)
from anyshipping.testing.contracts import ShippingHarness, TrackingHarness
from anyshipping.testing.data import domestic_request, international_request
from tests.conftest import FrozenClock
from tests.support.http_mock import Route, Router, fx, load_fixture


def _fake_shipping() -> ShippingHarness:
    def make() -> ShippingClient:
        return ShippingClient.from_dsn("fake://default", clock=FrozenClock())

    return ShippingHarness(
        name="fake",
        make_client=make,
        request=domestic_request(),
        capabilities=_caps(make().capabilities),
        calls=lambda c: c.backend.calls,  # type: ignore[attr-defined]
        purchase_status=PurchaseStatus.PURCHASED,
        evidence="fake",
    )


def _caps(capabilities: Mapping[Operation, Knowledge]) -> dict[Operation, Knowledge]:
    return {op: k for op, k in capabilities.items() if k is not Knowledge.UNKNOWN}


EASYPOST_CAPABILITIES = {
    Operation.QUOTE: Knowledge.SUPPORTED,
    Operation.PURCHASE: Knowledge.SUPPORTED,
    Operation.GET_PURCHASE: Knowledge.SUPPORTED,
    Operation.REFUND: Knowledge.SUPPORTED,
    Operation.CUSTOMS: Knowledge.SUPPORTED,
    Operation.MULTI_PARCEL: Knowledge.UNSUPPORTED,
    Operation.FETCH_DOCUMENT: Knowledge.UNSUPPORTED,
    Operation.PICKUP: Knowledge.UNSUPPORTED,
    Operation.ADDRESS_VALIDATION: Knowledge.UNSUPPORTED,
}
SHIPPO_CAPABILITIES = {**EASYPOST_CAPABILITIES, Operation.CUSTOMS: Knowledge.UNSUPPORTED}
TRACKING_CAPABILITIES = {
    Operation.TRACK: Knowledge.SUPPORTED,
    Operation.TRACK_BY_NUMBER: Knowledge.SUPPORTED,
    Operation.REGISTER_TRACKER: Knowledge.UNSUPPORTED,
    Operation.WEBHOOK_VERIFICATION: Knowledge.UNSUPPORTED,
}


def easypost_router() -> Router:
    return Router(
        [
            Route("POST", "/v2/shipments", Operation.QUOTE, fx("easypost", "shipment_create")),
            Route(
                "POST",
                r"/v2/shipments/[^/]+/buy",
                Operation.PURCHASE,
                fx("easypost", "shipment_buy"),
            ),
            Route(
                "POST",
                r"/v2/shipments/[^/]+/refund",
                Operation.REFUND,
                fx("easypost", "shipment_refund"),
            ),
            Route(
                "GET",
                r"/v2/shipments/[^/]+",
                Operation.GET_PURCHASE,
                fx("easypost", "shipment_retrieve"),
            ),
        ]
    )


def _client_with(
    router: Router,
    dsn: str,
    options: dict[str, object],
    kind: str = "shipping",
    allow_live: bool = False,
) -> Callable[[], object]:
    def make() -> object:
        sync, asyncc = router.clients()
        cls = ShippingClient if kind == "shipping" else TrackingClient
        client = cls.from_dsn(
            dsn,
            options=options,
            http_client=sync,
            async_http_client=asyncc,
            clock=FrozenClock(),
            allow_live=allow_live,
        )
        client._router = router  # type: ignore[attr-defined]  # test-only bookkeeping
        return client

    return make


def _easypost() -> ShippingHarness:
    def make() -> ShippingClient:
        return _client_with(
            easypost_router(), "easypost://warehouse?mode=test", {"api_key": "EZTKsynthetic"}
        )()  # type: ignore[return-value]

    return ShippingHarness(
        name="easypost",
        make_client=make,
        request=international_request(),
        capabilities=EASYPOST_CAPABILITIES,
        calls=lambda c: c._router.calls,  # type: ignore[attr-defined]
    )


def shippo_router() -> Router:
    return Router(
        [
            Route("POST", "/shipments/", Operation.QUOTE, fx("shippo", "shipment_create")),
            Route(
                "POST", "/transactions/", Operation.PURCHASE, fx("shippo", "transaction_success")
            ),
            Route(
                "GET",
                r"/transactions/[^/]+",
                Operation.GET_PURCHASE,
                fx("shippo", "transaction_success"),
            ),
            Route("POST", "/refunds/", Operation.REFUND, fx("shippo", "refund_queued")),
        ]
    )


def _shippo() -> ShippingHarness:
    def make() -> ShippingClient:
        return _client_with(
            shippo_router(), "shippo://shop?mode=test", {"api_token": "shippo_test_synthetic"}
        )()  # type: ignore[return-value]

    return ShippingHarness(
        name="shippo",
        make_client=make,
        request=domestic_request(),
        capabilities=SHIPPO_CAPABILITIES,
        calls=lambda c: c._router.calls,  # type: ignore[attr-defined]
    )


def _fake_tracking() -> TrackingHarness:
    def make() -> TrackingClient:
        return TrackingClient.from_dsn("fake://default", clock=FrozenClock())

    return TrackingHarness(
        name="fake",
        make_client=make,
        ref=TrackingRef(
            provider="fake",
            account="default",
            environment=Environment.TEST,
            tracking_number="FAKE0001",
        ),
        capabilities=TRACKING_CAPABILITIES,
        calls=lambda c: c.backend.calls,  # type: ignore[attr-defined]
        make_unknown_status_client=lambda: TrackingClient.from_dsn(
            "fake://default", options={"scenario": "unknown_code"}, clock=FrozenClock()
        ),
        evidence="fake",
    )


SHIP24_WEBHOOK_SECRET = "ship24-synthetic-webhook-secret"


def ship24_router(results: str = "results") -> Router:
    return Router(
        [
            Route(
                "GET",
                r"/public/v1/trackers/search/[^/]+/results",
                Operation.TRACK,
                fx("ship24", results),
            ),
            Route(
                "GET", r"/public/v1/trackers/[^/]+/results", Operation.TRACK, fx("ship24", results)
            ),
        ]
    )


def _ship24() -> TrackingHarness:
    def make_for(results: str) -> Callable[[], TrackingClient]:
        def make() -> TrackingClient:
            return _client_with(
                ship24_router(results),
                "ship24://observability?mode=live",
                {"api_key": "synthetic-key", "webhook_secrets": [SHIP24_WEBHOOK_SECRET]},
                kind="tracking",
                allow_live=True,
            )()  # type: ignore[return-value]

        return make

    ref = TrackingRef(
        provider="ship24",
        account="observability",
        environment=Environment.LIVE,
        tracker_id="trk-synthetic-1",
    )
    return TrackingHarness(
        name="ship24",
        make_client=make_for("results"),
        ref=ref,
        capabilities={**TRACKING_CAPABILITIES, Operation.WEBHOOK_VERIFICATION: Knowledge.SUPPORTED},
        calls=lambda c: c._router.calls,  # type: ignore[attr-defined]
        make_unknown_status_client=make_for("results_unknown_milestone"),
        webhook=(
            {"Authorization": f"Bearer {SHIP24_WEBHOOK_SECRET}"},
            json.dumps(load_fixture("ship24", "webhook_events")["body"]).encode(),
        ),
    )


SHIPPING_HARNESSES: dict[str, Callable[[], ShippingHarness]] = {
    "fake": _fake_shipping,
    "easypost": _easypost,
    "shippo": _shippo,
}
TRACKING_HARNESSES: dict[str, Callable[[], TrackingHarness]] = {
    "fake": _fake_tracking,
    "ship24": _ship24,
}
