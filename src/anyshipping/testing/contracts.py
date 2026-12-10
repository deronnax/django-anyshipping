"""Reusable provider conformance suite (requires ``pytest`` and ``pytest-asyncio``).

Plugin authors subclass :class:`ShippingBackendContract` / :class:`TrackingBackendContract` and
provide a ``harness`` fixture returning a :class:`ShippingHarness` / :class:`TrackingHarness`.
Every test runs in both execution modes (``sync`` and ``async``) through the public client.

Evidence is recorded with ``record_property`` (``kind``, ``backend``, ``mode``, ``operation``,
``evidence``) so CI can build a conformance report from actual outcomes. A fixture-backed pass
proves conformance to the generic contract and to the authored fixtures only - never live API
compatibility or geographic coverage.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from enum import Enum
from typing import Any, Literal

import pytest
from pydantic import BaseModel

from anyshipping.capabilities import AsyncSupport
from anyshipping.client import ShippingClient, TrackingClient
from anyshipping.enums import (
    DocumentType,
    Knowledge,
    Operation,
    PurchaseStatus,
    QuoteOutcome,
    ShipmentStatus,
)
from anyshipping.errors import (
    InvalidRequest,
    QuoteExpired,
    QuoteMismatch,
    UnsupportedOperation,
    WebhookAuthenticationError,
)
from anyshipping.models import ProviderRef, ShipmentRequest, TrackingRef

__all__ = [
    "Evidence",
    "ShippingBackendContract",
    "ShippingHarness",
    "TrackingBackendContract",
    "TrackingHarness",
    "assert_domain_types",
    "call",
]

Evidence = Literal["fake", "fixture", "sandbox"]
Mode = Literal["sync", "async"]
MODES: tuple[Mode, ...] = ("sync", "async")

_SCALARS = (str, int, bool, Decimal, datetime, date, bytes, Enum, type(None))


def assert_domain_types(obj: object, path: str = "result") -> None:
    """Assert that ``obj`` only contains anyshipping models and plain values."""
    if isinstance(obj, BaseModel):
        assert type(obj).__module__.startswith("anyshipping."), f"{path}: {type(obj)!r}"
        for name in type(obj).model_fields:
            assert_domain_types(getattr(obj, name), f"{path}.{name}")
    elif isinstance(obj, tuple | list):
        for index, item in enumerate(obj):
            assert_domain_types(item, f"{path}[{index}]")
    elif isinstance(obj, Mapping):
        for key, value in obj.items():
            assert isinstance(key, str), f"{path}: non-str key"
            assert_domain_types(value, f"{path}[{key!r}]")
    else:
        assert isinstance(obj, _SCALARS), f"{path}: unexpected type {type(obj)!r}"


async def call(client: Any, mode: Mode, method: str, *args: Any, **kwargs: Any) -> Any:
    """Call ``client.<method>`` (sync) or ``await client.a<method>`` (async)."""
    if mode == "sync":
        return getattr(client, method)(*args, **kwargs)
    return await getattr(client, "a" + method)(*args, **kwargs)


async def _close(client: Any, mode: Mode) -> None:
    if mode == "sync":
        client.close()
    else:
        await client.aclose()


@dataclass(frozen=True)
class ShippingHarness:
    """How to exercise one shipping backend deterministically."""

    name: str
    make_client: Callable[[], ShippingClient]
    """Return a *fresh* client wired to deterministic fixtures (never a live API)."""
    request: ShipmentRequest
    capabilities: Mapping[Operation, Knowledge]
    """Expected static capabilities (operations not listed must be UNKNOWN)."""
    calls: Callable[[ShippingClient], Mapping[Operation, int]]
    """Observed external calls per operation for that client."""
    purchase_status: PurchaseStatus | None = PurchaseStatus.PURCHASED
    """Outcome of purchasing the first quote in the fixtures (None: not exercisable)."""
    evidence: Evidence = "fixture"


@dataclass(frozen=True)
class TrackingHarness:
    name: str
    make_client: Callable[[], TrackingClient]
    ref: TrackingRef
    capabilities: Mapping[Operation, Knowledge]
    calls: Callable[[TrackingClient], Mapping[Operation, int]]
    make_unknown_status_client: Callable[[], TrackingClient] | None = None
    """Client whose fixtures return an unmapped provider status for ``ref`` (optional)."""
    webhook: tuple[Mapping[str, str], bytes] | None = None
    """An authentic ``(headers, body)`` webhook request; required when webhooks are supported."""
    evidence: Evidence = "fixture"
    extra: Mapping[str, Any] = field(default_factory=dict)


class ShippingBackendContract:
    """Generic shipping conformance tests. Provide a ``harness`` fixture."""

    @pytest.fixture(params=MODES)
    def mode(self, request: pytest.FixtureRequest) -> Mode:
        return request.param  # type: ignore[no-any-return]

    @pytest.fixture(autouse=True)
    def _evidence(
        self, record_property: Callable[[str, object], None], harness: ShippingHarness, mode: Mode
    ) -> None:
        record_property("kind", "shipping")
        record_property("backend", harness.name)
        record_property("mode", mode)
        record_property("evidence", harness.evidence)

    def test_capabilities_match_declaration(
        self, harness: ShippingHarness, record_property: Callable[[str, object], None]
    ) -> None:
        record_property("operation", "capabilities")
        client = harness.make_client()
        try:
            for op in Operation:
                expected = harness.capabilities.get(op, Knowledge.UNKNOWN)
                assert client.capabilities[op] is expected, op
            assert isinstance(client.async_support, AsyncSupport)
            for method in ("aquote", "apurchase", "aget_purchase", "arefund"):
                assert inspect.iscoroutinefunction(getattr(client.backend, method)), method
        finally:
            client.close()

    @pytest.mark.asyncio
    async def test_quote_is_bound_and_does_not_purchase(
        self, harness: ShippingHarness, mode: Mode, record_property: Callable[[str, object], None]
    ) -> None:
        record_property("operation", "quote")
        client = harness.make_client()
        try:
            result = await call(client, mode, "quote", harness.request)
            assert isinstance(result.outcome, QuoteOutcome)
            fingerprint = harness.request.fingerprint()
            for q in result.quotes:
                i = client.identity
                assert (q.provider, q.account, q.environment) == (
                    i.provider,
                    i.account,
                    i.environment,
                )
                assert q.request_fingerprint == fingerprint
                assert q.quoted_at.tzinfo is not None
            assert_domain_types(result)
            calls = harness.calls(client)
            assert calls.get(Operation.QUOTE, 0) >= 1
            assert calls.get(Operation.PURCHASE, 0) == 0
        finally:
            await _close(client, mode)

    @pytest.mark.asyncio
    async def test_purchase_guards_have_no_side_effects(
        self, harness: ShippingHarness, mode: Mode, record_property: Callable[[str, object], None]
    ) -> None:
        record_property("operation", "purchase_guards")
        client = harness.make_client()
        try:
            result = await call(client, mode, "quote", harness.request)
            if not result.quotes:
                pytest.skip("fixtures provide no quote to purchase")
            quote = result.quotes[0]
            other = harness.request.model_copy(update={"customer_reference": "other-intent"})
            with pytest.raises(QuoteMismatch):
                await call(client, mode, "purchase", other, quote, idempotency_key="intent-0001")
            foreign = quote.model_copy(update={"account": "someone-else"})
            with pytest.raises(QuoteMismatch):
                await call(
                    client,
                    mode,
                    "purchase",
                    harness.request,
                    foreign,
                    idempotency_key="intent-0001",
                )
            expired = quote.model_copy(
                update={"expires_at": quote.quoted_at - timedelta(seconds=1)}
            )
            with pytest.raises(QuoteExpired):
                await call(
                    client,
                    mode,
                    "purchase",
                    harness.request,
                    expired,
                    idempotency_key="intent-0001",
                )
            with pytest.raises(InvalidRequest):
                await call(client, mode, "purchase", harness.request, quote, idempotency_key="")
            assert harness.calls(client).get(Operation.PURCHASE, 0) == 0
        finally:
            await _close(client, mode)

    @pytest.mark.asyncio
    async def test_purchase_selected_quote_once(
        self, harness: ShippingHarness, mode: Mode, record_property: Callable[[str, object], None]
    ) -> None:
        record_property("operation", "purchase")
        if harness.purchase_status is None:
            pytest.skip("purchase not exercisable with these fixtures")
        client = harness.make_client()
        try:
            result = await call(client, mode, "quote", harness.request)
            quote = result.quotes[0]
            purchase = await call(
                client, mode, "purchase", harness.request, quote, idempotency_key="intent-0001"
            )
            assert purchase.status is harness.purchase_status
            i = client.identity
            assert (purchase.ref.provider, purchase.ref.account, purchase.ref.environment) == (
                i.provider,
                i.account,
                i.environment,
            )
            if purchase.status is PurchaseStatus.PURCHASED:
                assert any(d.type is DocumentType.LABEL for d in purchase.documents)
            else:
                assert purchase.reconciliation_ref is not None
            assert_domain_types(purchase)
            assert harness.calls(client).get(Operation.PURCHASE, 0) == 1
        finally:
            await _close(client, mode)

    @pytest.mark.asyncio
    async def test_foreign_reference_rejected(
        self, harness: ShippingHarness, mode: Mode, record_property: Callable[[str, object], None]
    ) -> None:
        record_property("operation", "get_purchase")
        client = harness.make_client()
        try:
            i = client.identity
            ref = ProviderRef(
                provider=i.provider,
                account="someone-else",
                environment=i.environment,
                resource="shipment",
                external_id="x",
            )
            with pytest.raises((QuoteMismatch, UnsupportedOperation)):
                await call(client, mode, "get_purchase", ref)
            assert harness.calls(client).get(Operation.GET_PURCHASE, 0) == 0
        finally:
            await _close(client, mode)

    @pytest.mark.asyncio
    async def test_unsupported_operations_raise_without_calls(
        self, harness: ShippingHarness, mode: Mode, record_property: Callable[[str, object], None]
    ) -> None:
        record_property("operation", "unsupported")
        client = harness.make_client()
        try:
            i = client.identity
            ref = ProviderRef(
                provider=i.provider,
                account=i.account,
                environment=i.environment,
                resource="shipment",
                external_id="x",
            )
            checked = 0
            if client.capabilities[Operation.REFUND] is not Knowledge.SUPPORTED:
                with pytest.raises(UnsupportedOperation):
                    await call(client, mode, "refund", ref, idempotency_key="intent-0001")
                checked += 1
            if client.capabilities[Operation.MULTI_PARCEL] is not Knowledge.SUPPORTED:
                multi = harness.request.model_copy(update={"parcels": harness.request.parcels * 2})
                with pytest.raises((InvalidRequest, UnsupportedOperation)):
                    await call(client, mode, "quote", multi)
                checked += 1
            calls = harness.calls(client)
            assert calls.get(Operation.REFUND, 0) == 0
            assert calls.get(Operation.QUOTE, 0) == 0
            if not checked:
                pytest.skip("backend declares every probed operation as supported")
        finally:
            await _close(client, mode)

    @pytest.mark.asyncio
    async def test_lifecycle(
        self, harness: ShippingHarness, mode: Mode, record_property: Callable[[str, object], None]
    ) -> None:
        record_property("operation", "lifecycle")
        if mode == "sync":
            with harness.make_client() as client:
                client.quote(harness.request)
            client.close()  # idempotent
        else:
            async with harness.make_client() as client:
                await client.aquote(harness.request)
            await client.aclose()


class TrackingBackendContract:
    """Generic tracking conformance tests. Provide a ``harness`` fixture."""

    @pytest.fixture(params=MODES)
    def mode(self, request: pytest.FixtureRequest) -> Mode:
        return request.param  # type: ignore[no-any-return]

    @pytest.fixture(autouse=True)
    def _evidence(
        self, record_property: Callable[[str, object], None], harness: TrackingHarness, mode: Mode
    ) -> None:
        record_property("kind", "tracking")
        record_property("backend", harness.name)
        record_property("mode", mode)
        record_property("evidence", harness.evidence)

    def test_capabilities_match_declaration(
        self, harness: TrackingHarness, record_property: Callable[[str, object], None]
    ) -> None:
        record_property("operation", "capabilities")
        client = harness.make_client()
        try:
            for op in Operation:
                assert client.capabilities[op] is harness.capabilities.get(op, Knowledge.UNKNOWN)
            assert inspect.iscoroutinefunction(client.backend.aget_status)  # type: ignore[attr-defined]
        finally:
            client.close()

    @pytest.mark.asyncio
    async def test_status_is_bound_and_deduplicated(
        self, harness: TrackingHarness, mode: Mode, record_property: Callable[[str, object], None]
    ) -> None:
        record_property("operation", "track")
        client = harness.make_client()
        try:
            snapshot = await call(client, mode, "get_status", harness.ref)
            i = client.identity
            assert (snapshot.ref.provider, snapshot.ref.account, snapshot.ref.environment) == (
                i.provider,
                i.account,
                i.environment,
            )
            ids = [e.event_id for e in snapshot.events if e.event_id is not None]
            assert len(ids) == len(set(ids))
            assert isinstance(snapshot.status, ShipmentStatus)
            assert snapshot.retrieved_at.tzinfo is not None
            assert_domain_types(snapshot)
            assert harness.calls(client).get(Operation.REGISTER_TRACKER, 0) == 0
        finally:
            await _close(client, mode)

    @pytest.mark.asyncio
    async def test_foreign_reference_rejected(
        self, harness: TrackingHarness, mode: Mode, record_property: Callable[[str, object], None]
    ) -> None:
        record_property("operation", "track_isolation")
        client = harness.make_client()
        try:
            foreign = harness.ref.model_copy(update={"account": "someone-else"})
            with pytest.raises(QuoteMismatch):
                await call(client, mode, "get_status", foreign)
            assert harness.calls(client).get(Operation.TRACK, 0) == 0
        finally:
            await _close(client, mode)

    @pytest.mark.asyncio
    async def test_tracker_registration_is_explicit(
        self, harness: TrackingHarness, mode: Mode, record_property: Callable[[str, object], None]
    ) -> None:
        record_property("operation", "register_tracker")
        client = harness.make_client()
        try:
            if client.capabilities[Operation.REGISTER_TRACKER] is Knowledge.SUPPORTED:
                pytest.skip("registration supported: covered by provider-specific tests")
            with pytest.raises(UnsupportedOperation):
                await call(
                    client, mode, "register_tracker", "TEST0000", idempotency_key="intent-0001"
                )
            assert harness.calls(client).get(Operation.REGISTER_TRACKER, 0) == 0
        finally:
            await _close(client, mode)

    @pytest.mark.asyncio
    async def test_unknown_status_is_not_terminal(
        self, harness: TrackingHarness, mode: Mode, record_property: Callable[[str, object], None]
    ) -> None:
        record_property("operation", "status_mapping")
        if harness.make_unknown_status_client is None:
            pytest.skip("harness provides no unmapped-status fixture")
        client = harness.make_unknown_status_client()
        try:
            snapshot = await call(client, mode, "get_status", harness.ref)
            assert snapshot.status is ShipmentStatus.UNKNOWN
            assert snapshot.provider_status_code is not None
        finally:
            await _close(client, mode)

    def test_webhooks_are_authenticated_before_parsing(
        self, harness: TrackingHarness, record_property: Callable[[str, object], None]
    ) -> None:
        record_property("operation", "webhook_verification")
        client = harness.make_client()
        try:
            if client.capabilities[Operation.WEBHOOK_VERIFICATION] is not Knowledge.SUPPORTED:
                with pytest.raises(UnsupportedOperation):
                    client.receive_webhook({}, b"{}")
                return
            assert harness.webhook is not None, "webhooks supported: harness must provide one"
            headers, body = harness.webhook
            updates = client.receive_webhook(headers, body)
            assert updates
            i = client.identity
            for update in updates:
                assert (update.ref.provider, update.ref.account, update.ref.environment) == (
                    i.provider,
                    i.account,
                    i.environment,
                )
                assert update.received_at.tzinfo is not None
                assert_domain_types(update)
            for bad in ({}, {"Authorization": "Bearer not-the-secret"}):
                # An unauthenticated request fails even with a malformed body: never parsed.
                with pytest.raises(WebhookAuthenticationError):
                    client.receive_webhook(bad, b"not json")
            assert harness.calls(client).get(Operation.TRACK, 0) == 0
        finally:
            client.close()
