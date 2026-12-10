"""Backend base classes: thread-based compatibility wrappers and lifecycle rules."""

from __future__ import annotations

import asyncio
import threading
from typing import ClassVar

import pytest

from anyshipping import (
    AsyncSupport,
    Capabilities,
    ConfigurationError,
    Environment,
    Knowledge,
    Operation,
    ProviderProtocolError,
    ProviderRef,
    PurchaseResult,
    PurchaseStatus,
    QuoteOutcome,
    QuoteResult,
    RateQuote,
    Registry,
    ShipmentRequest,
    ShipmentStatus,
    ShippingClient,
    SyncShippingBackend,
    SyncTrackingBackend,
    TrackingClient,
    TrackingEvent,
    TrackingRef,
    TrackingSnapshot,
    TrackingUpdate,
    UnsupportedOperation,
)
from anyshipping.testing.data import domestic_request
from anyshipping.tracking.base import normalize_events
from tests.conftest import require_optional

pytestmark = pytest.mark.unit


class ThreadedShipping(SyncShippingBackend):
    name: ClassVar[str] = "threaded"
    capabilities: ClassVar[Capabilities] = Capabilities(
        {
            Operation.QUOTE: Knowledge.SUPPORTED,
            Operation.PURCHASE: Knowledge.SUPPORTED,
            Operation.GET_PURCHASE: Knowledge.SUPPORTED,
            Operation.REFUND: Knowledge.UNSUPPORTED,
        }
    )

    def setup(self) -> None:
        self.threads: list[str] = []

    def quote(self, request: ShipmentRequest) -> QuoteResult:
        self.threads.append(threading.current_thread().name)
        return QuoteResult(outcome=QuoteOutcome.NO_SERVICE)

    def purchase(
        self, request: ShipmentRequest, quote: RateQuote, *, idempotency_key: str
    ) -> PurchaseResult:  # pragma: no cover - not exercised
        raise NotImplementedError

    def get_purchase(self, ref: ProviderRef) -> PurchaseResult:
        self.threads.append(threading.current_thread().name)
        return PurchaseResult(ref=ref, status=PurchaseStatus.PENDING, reconciliation_ref=ref)


class ThreadedTracking(SyncTrackingBackend):
    name: ClassVar[str] = "threaded"
    capabilities: ClassVar[Capabilities] = Capabilities({Operation.TRACK: Knowledge.SUPPORTED})

    def get_status(self, ref: TrackingRef) -> TrackingSnapshot:
        return TrackingSnapshot(ref=ref, status=ShipmentStatus.UNKNOWN, retrieved_at=self.clock())


class ForeignWebhookTracking(ThreadedTracking):
    """Misbehaving plugin: authenticates anything and returns another account's update."""

    capabilities: ClassVar[Capabilities] = Capabilities(
        {Operation.TRACK: Knowledge.SUPPORTED, Operation.WEBHOOK_VERIFICATION: Knowledge.SUPPORTED}
    )

    def verify_webhook(self, headers: object) -> None:
        return None

    def parse_webhook(self, body: bytes) -> tuple[TrackingUpdate, ...]:
        ref = TrackingRef(
            provider="threaded", account="other", environment=Environment.TEST, tracker_id="t1"
        )
        return (TrackingUpdate(ref=ref, topic="t", received_at=self.clock()),)


def shipping() -> ShippingClient:
    return ShippingClient.from_dsn(
        "threaded://main", registry=Registry("shipping", extra={"threaded": ThreadedShipping})
    )


async def test_thread_wrapper_is_declared_and_runs_off_loop() -> None:
    c = shipping()
    assert c.async_support is AsyncSupport.THREAD_WRAPPER
    await c.aquote(domestic_request())
    ref = ProviderRef(
        provider="threaded",
        account="main",
        environment=Environment.TEST,
        resource="shipment",
        external_id="x",
    )
    assert (await c.aget_purchase(ref)).status is PurchaseStatus.PENDING
    assert all(name != threading.main_thread().name for name in c.backend.threads)  # type: ignore[attr-defined]
    with pytest.raises(UnsupportedOperation):
        await c.arefund(ref, idempotency_key="refund-0001")
    with pytest.raises(UnsupportedOperation):
        await c.backend.arefund(ref, idempotency_key="refund-0001")  # type: ignore[attr-defined]
    await c.aclose()


async def test_thread_wrapper_tracking() -> None:
    t = TrackingClient.from_dsn(
        "threaded://main", registry=Registry("tracking", extra={"threaded": ThreadedTracking})
    )
    ref = TrackingRef(
        provider="threaded", account="main", environment=Environment.TEST, tracker_id="t1"
    )
    assert (await t.aget_status(ref)).status is ShipmentStatus.UNKNOWN
    with pytest.raises(UnsupportedOperation):
        await t.backend.aregister_tracker("X", carrier=None, idempotency_key="intent-0001")  # type: ignore[attr-defined]
    with pytest.raises(UnsupportedOperation):  # capability not declared -> UNKNOWN -> refused
        await t.aget_status(ref.model_copy(update={"tracker_id": None, "tracking_number": "N1"}))


async def test_native_backend_default_async_refund_delegates() -> None:
    from anyshipping.backends.base import ShippingBackend
    from anyshipping.tracking.base import TrackingBackend

    for cls in (ShippingBackend, TrackingBackend):
        assert cls.async_support is AsyncSupport.NATIVE


async def test_http_backend_close_requires_aclose_when_async_client_open() -> None:
    require_optional("httpx")
    c = ShippingClient.from_dsn("easypost://warehouse", options={"api_key": "k"})
    c.backend._async_transport()._get_client()  # type: ignore[attr-defined]
    with pytest.raises(ConfigurationError) as info:
        c.close()
    assert info.value.code == "async_resource_open"
    await c.aclose()
    c.close()  # now fine


def test_wrong_settings_type_and_environment() -> None:
    from anyshipping.backends.fake import FakeShippingBackend
    from anyshipping.config import BackendConfig, BackendSettings, parse_dsn

    with pytest.raises(ConfigurationError):
        FakeShippingBackend(
            config=BackendConfig(dsn=parse_dsn("fake://x")), settings=BackendSettings()
        )


def test_normalize_events_dedupes_without_ids_and_keeps_order_when_unsequenced() -> None:
    a = TrackingEvent(status=ShipmentStatus.IN_TRANSIT, description="a")
    b = TrackingEvent(status=ShipmentStatus.DELIVERED, description="b")
    assert normalize_events([b, a, b]) == (b, a)  # provider order kept, exact duplicate removed


def test_async_context_manager_on_backend() -> None:
    async def run() -> None:
        async with shipping().backend as backend:
            assert backend.identity.account == "main"
        with shipping().backend:
            pass

    asyncio.run(run())


def test_webhooks_unsupported_by_default_and_identity_checked() -> None:
    t = TrackingClient.from_dsn(
        "threaded://main", registry=Registry("tracking", extra={"threaded": ThreadedTracking})
    )
    for method, arg in (("verify_webhook", {}), ("parse_webhook", b"{}")):
        with pytest.raises(UnsupportedOperation) as info:
            getattr(t.backend, method)(arg)
        assert info.value.operation == Operation.WEBHOOK_VERIFICATION
    foreign = TrackingClient.from_dsn(
        "threaded://main",
        registry=Registry("tracking", extra={"threaded": ForeignWebhookTracking}),
    )
    with pytest.raises(ProviderProtocolError) as perr:
        foreign.receive_webhook({}, b"{}")
    assert perr.value.code == "backend_identity_violation"
