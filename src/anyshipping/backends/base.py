"""Shipping backend contracts.

Three ways to implement a backend:

* :class:`HttpShippingBackend` - recommended for HTTP providers. Write each operation once as a
  sans-I/O *flow*; sync and native async methods are derived from it.
* :class:`SyncShippingBackend` - write only the sync methods; the ``a*`` methods run them in a
  worker thread and the backend reports :attr:`AsyncSupport.THREAD_WRAPPER`.
* Subclass :class:`ShippingBackend` directly and implement both modes natively.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, ClassVar

from anyshipping._backend import Backend, HttpMixin, run_in_thread
from anyshipping.capabilities import AsyncSupport
from anyshipping.enums import Operation
from anyshipping.errors import UnsupportedOperation

if TYPE_CHECKING:
    from anyshipping.models import (
        ProviderRef,
        PurchaseResult,
        QuoteResult,
        RateQuote,
        RefundResult,
        ShipmentRequest,
    )
    from anyshipping.transport import Flow

__all__ = ["HttpShippingBackend", "ShippingBackend", "SyncShippingBackend"]


class ShippingBackend(Backend, ABC):
    """Provider-facing shipping contract (sync and async, Django-style ``a`` prefix).

    Backends receive requests already validated by :class:`~anyshipping.ShippingClient`
    (identity, request binding, quote expiry, live authorization). They must:

    * never buy a label while quoting;
    * never retry a purchase or refund automatically;
    * report ``PENDING`` / ``UNKNOWN_OUTCOME`` honestly and never return an empty label as success.
    """

    @abstractmethod
    def quote(self, request: ShipmentRequest) -> QuoteResult: ...

    @abstractmethod
    async def aquote(self, request: ShipmentRequest) -> QuoteResult: ...

    @abstractmethod
    def purchase(
        self, request: ShipmentRequest, quote: RateQuote, *, idempotency_key: str
    ) -> PurchaseResult: ...

    @abstractmethod
    async def apurchase(
        self, request: ShipmentRequest, quote: RateQuote, *, idempotency_key: str
    ) -> PurchaseResult: ...

    @abstractmethod
    def get_purchase(self, ref: ProviderRef) -> PurchaseResult: ...

    @abstractmethod
    async def aget_purchase(self, ref: ProviderRef) -> PurchaseResult: ...

    def refund(self, ref: ProviderRef, *, idempotency_key: str) -> RefundResult:
        raise UnsupportedOperation(
            "refund is not implemented by this backend",
            provider=self.identity.provider,
            operation=Operation.REFUND,
        )

    async def arefund(self, ref: ProviderRef, *, idempotency_key: str) -> RefundResult:
        return self.refund(ref, idempotency_key=idempotency_key)


class SyncShippingBackend(ShippingBackend):
    """Base for sync-only plugins: ``a*`` methods are thread-based compatibility wrappers.

    Cancelling an awaited wrapper does **not** stop the underlying call: a cancelled
    ``apurchase`` must be treated as an unknown outcome and reconciled.
    """

    async_support: ClassVar[AsyncSupport] = AsyncSupport.THREAD_WRAPPER

    async def aquote(self, request: ShipmentRequest) -> QuoteResult:
        return await run_in_thread(lambda: self.quote(request))

    async def apurchase(
        self, request: ShipmentRequest, quote: RateQuote, *, idempotency_key: str
    ) -> PurchaseResult:
        return await run_in_thread(
            lambda: self.purchase(request, quote, idempotency_key=idempotency_key)
        )

    async def aget_purchase(self, ref: ProviderRef) -> PurchaseResult:
        return await run_in_thread(lambda: self.get_purchase(ref))

    async def arefund(self, ref: ProviderRef, *, idempotency_key: str) -> RefundResult:
        return await run_in_thread(lambda: self.refund(ref, idempotency_key=idempotency_key))


class HttpShippingBackend(HttpMixin, ShippingBackend):
    """Base for HTTP adapters: implement the ``*_flow`` methods once, get both modes natively."""

    @abstractmethod
    def quote_flow(self, request: ShipmentRequest) -> Flow[QuoteResult]: ...

    @abstractmethod
    def purchase_flow(
        self, request: ShipmentRequest, quote: RateQuote, *, idempotency_key: str
    ) -> Flow[PurchaseResult]: ...

    @abstractmethod
    def get_purchase_flow(self, ref: ProviderRef) -> Flow[PurchaseResult]: ...

    def refund_flow(self, ref: ProviderRef, *, idempotency_key: str) -> Flow[RefundResult]:
        raise UnsupportedOperation(
            "refund is not implemented by this backend",
            provider=self.identity.provider,
            operation=Operation.REFUND,
        )

    def quote(self, request: ShipmentRequest) -> QuoteResult:
        return self._run(self.quote_flow(request))

    async def aquote(self, request: ShipmentRequest) -> QuoteResult:
        return await self._arun(self.quote_flow(request))

    def purchase(
        self, request: ShipmentRequest, quote: RateQuote, *, idempotency_key: str
    ) -> PurchaseResult:
        return self._run(self.purchase_flow(request, quote, idempotency_key=idempotency_key))

    async def apurchase(
        self, request: ShipmentRequest, quote: RateQuote, *, idempotency_key: str
    ) -> PurchaseResult:
        return await self._arun(self.purchase_flow(request, quote, idempotency_key=idempotency_key))

    def get_purchase(self, ref: ProviderRef) -> PurchaseResult:
        return self._run(self.get_purchase_flow(ref))

    async def aget_purchase(self, ref: ProviderRef) -> PurchaseResult:
        return await self._arun(self.get_purchase_flow(ref))

    def refund(self, ref: ProviderRef, *, idempotency_key: str) -> RefundResult:
        return self._run(self.refund_flow(ref, idempotency_key=idempotency_key))

    async def arefund(self, ref: ProviderRef, *, idempotency_key: str) -> RefundResult:
        return await self._arun(self.refund_flow(ref, idempotency_key=idempotency_key))
