"""Facade behaviour with the fake backend, in both execution modes."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest

from anyshipping import (
    ConfigurationError,
    Environment,
    InvalidRequest,
    Operation,
    ProviderRejectedRequest,
    PurchaseOutcomeUnknown,
    PurchaseStatus,
    QuoteExpired,
    QuoteMismatch,
    QuoteOutcome,
    RefundStatus,
    ServicePreferences,
    ShipmentStatus,
    ShippingClient,
    TrackingClient,
    TrackingRef,
    UnsupportedOperation,
    select_quote,
)
from anyshipping.backends.fake import FAKE_LABEL_MEDIA_TYPE
from anyshipping.testing.contracts import call
from anyshipping.testing.data import domestic_request
from tests.conftest import FrozenClock

pytestmark = pytest.mark.unit
MODES = pytest.mark.parametrize("mode", ["sync", "async"])


def client(scenario: str = "success", **kwargs: Any) -> ShippingClient:
    return ShippingClient.from_dsn(
        "fake://default",
        options={"scenario": scenario},
        clock=kwargs.pop("clock", FrozenClock()),
        **kwargs,
    )


@MODES
async def test_full_flow(mode: str) -> None:
    c = client()
    req = domestic_request()
    result = await call(c, mode, "quote", req)
    assert result.outcome is QuoteOutcome.QUOTED and len(result.quotes) == 2
    quote = select_quote(result, service="FAKE-EXPRESS")
    purchase = await call(c, mode, "purchase", req, quote, idempotency_key="intent-0001")
    assert purchase.status is PurchaseStatus.PURCHASED
    label = purchase.documents[0]
    assert label.is_test_artifact and label.media_type == FAKE_LABEL_MEDIA_TYPE
    assert b"NOT A VALID SHIPPING LABEL" in (label.content or b"")
    again = await call(c, mode, "get_purchase", purchase.ref)
    assert again.status is PurchaseStatus.PURCHASED
    refund = await call(c, mode, "refund", purchase.ref, idempotency_key="refund-0001")
    assert refund.status is RefundStatus.PENDING
    assert c.backend.calls[Operation.PURCHASE] == 1  # type: ignore[attr-defined]


async def test_idempotent_replay_does_not_charge_twice() -> None:
    c = client()
    req = domestic_request()
    quotes = c.quote(req).quotes
    first = c.purchase(req, quotes[0], idempotency_key="intent-0001")
    second = c.purchase(req, quotes[0], idempotency_key="intent-0001")
    assert first == second
    assert c.backend.external_charges == 1  # type: ignore[attr-defined]
    with pytest.raises(InvalidRequest) as info:
        c.purchase(req, quotes[1], idempotency_key="intent-0001")
    assert info.value.code == "idempotency_key_reused"


@MODES
async def test_no_rates_is_not_an_error(mode: str) -> None:
    result = await call(client("no_rates"), mode, "quote", domestic_request())
    assert result.outcome is QuoteOutcome.NO_SERVICE and result.quotes == ()


@MODES
async def test_partial_and_rejected(mode: str) -> None:
    partial = await call(client("partial"), mode, "quote", domestic_request())
    assert partial.outcome is QuoteOutcome.PARTIAL and partial.diagnostics
    with pytest.raises(ProviderRejectedRequest) as info:
        await call(client("rejected"), mode, "quote", domestic_request())
    assert info.value.issues


@MODES
async def test_pending_then_reconciled(mode: str) -> None:
    c = client("pending")
    req = domestic_request()
    quote = c.quote(req).quotes[0]
    p = await call(c, mode, "purchase", req, quote, idempotency_key="intent-0001")
    assert p.status is PurchaseStatus.PENDING and p.documents == ()
    assert p.reconciliation_ref is not None
    first = await call(c, mode, "get_purchase", p.reconciliation_ref)
    assert first.status is PurchaseStatus.PENDING
    second = await call(c, mode, "get_purchase", p.reconciliation_ref)
    assert second.status is PurchaseStatus.PURCHASED


@MODES
@pytest.mark.parametrize(
    ("applied", "expected"), [(True, PurchaseStatus.PURCHASED), (False, PurchaseStatus.FAILED)]
)
async def test_ambiguous_outcome_is_reconciled_not_retried(
    mode: str, applied: bool, expected: PurchaseStatus
) -> None:
    c = ShippingClient.from_dsn(
        "fake://default",
        clock=FrozenClock(),
        options={"scenario": "ambiguous", "ambiguous_purchase_applied": applied},
    )
    req = domestic_request()
    quote = c.quote(req).quotes[0]
    with pytest.raises(PurchaseOutcomeUnknown) as info:
        await call(c, mode, "purchase", req, quote, idempotency_key="intent-0001")
    ref = info.value.reconciliation_ref
    assert ref is not None
    assert c.backend.calls[Operation.PURCHASE] == 1  # type: ignore[attr-defined]
    reconciled = await call(c, mode, "get_purchase", ref)
    assert reconciled.status is expected
    assert c.backend.calls[Operation.PURCHASE] == 1  # type: ignore[attr-defined]


async def test_purchase_failed_status() -> None:
    c = client("purchase_failed")
    req = domestic_request()
    p = c.purchase(req, c.quote(req).quotes[0], idempotency_key="intent-0001")
    assert p.status is PurchaseStatus.FAILED and p.warnings
    assert c.backend.external_charges == 0  # type: ignore[attr-defined]


async def test_expired_quote_and_max_age() -> None:
    clock = FrozenClock()
    c = client("quote_expired", clock=clock)
    req = domestic_request()
    with pytest.raises(QuoteExpired):
        c.purchase(req, c.quote(req).quotes[0], idempotency_key="intent-0001")
    c2 = ShippingClient.from_dsn(
        "fake://default",
        options={"quote_ttl_seconds": None},
        quote_max_age=timedelta(minutes=5),
        clock=clock,
    )
    quote = c2.quote(req).quotes[0]
    assert quote.expires_at is None
    clock.now += timedelta(minutes=6)
    with pytest.raises(QuoteExpired) as info:
        c2.purchase(req, quote, idempotency_key="intent-0001")
    assert info.value.code == "quote_too_old"


async def test_quote_from_another_backend_instance_is_rejected_by_provider() -> None:
    req = domestic_request()
    quote = client().quote(req).quotes[0]
    with pytest.raises(QuoteMismatch):
        client().purchase(req, quote, idempotency_key="intent-0001")


async def test_service_preferences_filter_with_diagnostics() -> None:
    req = domestic_request().model_copy(
        update={"service_preferences": ServicePreferences(services=("FAKE-ECONOMY",))}
    )
    result = client().quote(req)
    assert [q.service for q in result.quotes] == ["FAKE-ECONOMY"]
    assert any(d.code == "excluded_by_preference" for d in result.diagnostics)
    none = domestic_request().model_copy(
        update={"service_preferences": ServicePreferences(carriers=("nobody",))}
    )
    assert client().quote(none).outcome is QuoteOutcome.NO_SERVICE
    partial = domestic_request().model_copy(
        update={"service_preferences": ServicePreferences(carriers=("fake-carrier",))}
    )
    assert client("partial").quote(partial).outcome is QuoteOutcome.PARTIAL


async def test_select_quote_is_explicit() -> None:
    result = client().quote(domestic_request())
    with pytest.raises(InvalidRequest):
        select_quote(result)
    with pytest.raises(InvalidRequest) as info:
        select_quote(result, carrier="fake-carrier")
    assert info.value.code == "selection_ambiguous"
    with pytest.raises(InvalidRequest) as info:
        select_quote(result, service="nope")
    assert info.value.code == "selection_not_found"
    assert select_quote(result, quote_id=result.quotes[0].quote_id) is result.quotes[0]
    assert select_quote(result, service="fake-express").service == "FAKE-EXPRESS"


async def test_multi_parcel_rejected_not_split() -> None:
    c = client()
    req = domestic_request()
    multi = req.model_copy(update={"parcels": req.parcels * 2})
    with pytest.raises(InvalidRequest) as info:
        c.quote(multi)
    assert info.value.code == "multi_parcel_unsupported"
    assert c.backend.calls[Operation.QUOTE] == 0  # type: ignore[attr-defined]


@pytest.mark.parametrize("key", ["", "short", "has space here", "é" * 10, 123])
async def test_idempotency_key_validation(key: object) -> None:
    c = client()
    req = domestic_request()
    with pytest.raises(InvalidRequest):
        c.purchase(req, c.quote(req).quotes[0], idempotency_key=key)  # type: ignore[arg-type]


async def test_live_mode_requires_allow_live() -> None:
    with pytest.raises(ConfigurationError):
        ShippingClient.from_dsn("fake://default?mode=live")
    live = ShippingClient.from_dsn("fake://default?mode=live", allow_live=True)
    assert live.identity.environment is Environment.LIVE


async def test_unknown_option_rejected_without_echo() -> None:
    with pytest.raises(ConfigurationError) as info:
        ShippingClient.from_dsn("fake://default", options={"scenario": "s3cr3t-value"})
    assert "s3cr3t-value" not in str(info.value)
    with pytest.raises(ConfigurationError) as info:
        ShippingClient.from_dsn("fake://default", options={"base_url": "https://evil.example"})
    assert info.value.code == "reserved_option"


async def test_wrong_backend_kinds() -> None:
    tc = TrackingClient.from_dsn("fake://default")
    with pytest.raises(ConfigurationError):
        ShippingClient(tc.backend)  # type: ignore[arg-type]
    with pytest.raises(ConfigurationError):
        TrackingClient(client().backend)  # type: ignore[arg-type]
    assert "fake://default" in repr(tc) and "fake://default" in repr(tc.backend)


@MODES
async def test_tracking_flow(mode: str) -> None:
    t = TrackingClient.from_dsn(
        "fake://default", options={"scenario": "delivered"}, clock=FrozenClock()
    )
    ref = TrackingRef(
        provider="fake", account="default", environment=Environment.TEST, tracker_id="trk-1"
    )
    snap = await call(t, mode, "get_status", ref)
    assert snap.status is ShipmentStatus.DELIVERED
    assert [e.sequence for e in snap.events] == [1, 2, 3, 4]
    with pytest.raises(UnsupportedOperation):
        await call(t, mode, "register_tracker", "X1234567", idempotency_key="intent-0001")


@MODES
async def test_tracking_empty_and_not_found(mode: str) -> None:
    ref = TrackingRef(
        provider="fake", account="default", environment=Environment.TEST, tracking_number="NOPE"
    )
    empty = await call(
        TrackingClient.from_dsn("fake://default", options={"scenario": "empty"}),
        mode,
        "get_status",
        ref,
    )
    assert empty.status is ShipmentStatus.UNKNOWN and empty.events == ()
    assert empty.warnings[0].code == "no_events"
    with pytest.raises(ProviderRejectedRequest):
        await call(
            TrackingClient.from_dsn("fake://default", options={"scenario": "not_found"}),
            mode,
            "get_status",
            ref,
        )


async def test_cancellation_propagates_and_client_stays_usable() -> None:
    import asyncio

    c = client()
    req = domestic_request()
    task = asyncio.create_task(c.aquote(req))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (await c.aquote(req)).quotes
    async with c:
        pass
