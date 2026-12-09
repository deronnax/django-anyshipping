"""Deterministic in-memory shipping backend for tests and demos.

* No network access, no money movement, no real carrier coverage: every country pair receives the
  same synthetic quotes, which proves nothing about real-world serviceability.
* Documents are visibly marked as invalid test artifacts and can never be used as labels.
* Behaviour is selected by ``OPTIONS["scenario"]`` and observable through :attr:`calls` and
  :attr:`external_charges`.
"""

from __future__ import annotations

import asyncio
import hashlib
from collections import Counter
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from enum import StrEnum
from typing import ClassVar

from pydantic import Field

from anyshipping.backends.base import ShippingBackend
from anyshipping.capabilities import AsyncSupport, Capabilities
from anyshipping.config import BackendSettings
from anyshipping.enums import (
    ChargeKind,
    DocumentType,
    IssueSource,
    Knowledge,
    Operation,
    PurchaseStatus,
    QuoteOutcome,
    RefundStatus,
    Severity,
)
from anyshipping.errors import (
    ConfigurationError,
    InvalidRequest,
    ProviderRejectedRequest,
    PurchaseOutcomeUnknown,
    QuoteMismatch,
)
from anyshipping.models import (
    Charge,
    CurrencyCode,
    DeliveryEstimate,
    Issue,
    Money,
    ProviderRef,
    PurchaseResult,
    QuoteResult,
    RateQuote,
    RefundResult,
    ShipmentRequest,
    ShippingDocument,
    TrackingRef,
)

__all__ = ["FAKE_LABEL_MEDIA_TYPE", "FakeScenario", "FakeShippingBackend", "FakeShippingSettings"]

FAKE_LABEL_MEDIA_TYPE = "application/vnd.anyshipping.fake-label+text"
_FAKE_BANNER = b"FAKE TEST ARTIFACT - NOT A VALID SHIPPING LABEL - DO NOT SHIP\n"
_SERVICES = (("FAKE-ECONOMY", Decimal("4.20"), 5, 8), ("FAKE-EXPRESS", Decimal("11.90"), 1, 2))


class FakeScenario(StrEnum):
    SUCCESS = "success"
    REJECTED = "rejected"
    """Quote is rejected by the 'provider' (ProviderRejectedRequest)."""
    NO_RATES = "no_rates"
    PARTIAL = "partial"
    QUOTE_EXPIRED = "quote_expired"
    """Quotes are returned already expired."""
    PENDING = "pending"
    """Purchase returns PENDING; resolves to PURCHASED after ``pending_polls`` reads."""
    AMBIGUOUS = "ambiguous"
    """Purchase raises PurchaseOutcomeUnknown; reconciliation reveals the real outcome."""
    PURCHASE_FAILED = "purchase_failed"


class FakeShippingSettings(BackendSettings):
    scenario: FakeScenario = FakeScenario.SUCCESS
    currency: CurrencyCode = "EUR"
    quote_ttl_seconds: int | None = Field(default=900, gt=0)
    pending_polls: int = Field(default=1, ge=0)
    ambiguous_purchase_applied: bool = True
    """In the AMBIGUOUS scenario, whether the 'provider' actually bought the label."""


@dataclass
class _Purchase:
    quote: RateQuote
    idempotency_key: str
    status: PurchaseStatus
    polls: int = 0
    refunded: bool = False


def _h(*parts: str) -> str:
    return hashlib.sha256("|".join(parts).encode()).hexdigest()


class FakeShippingBackend(ShippingBackend):
    name: ClassVar[str] = "fake"
    async_support: ClassVar[AsyncSupport] = AsyncSupport.NATIVE
    Settings: ClassVar[type[BackendSettings]] = FakeShippingSettings
    capabilities: ClassVar[Capabilities] = Capabilities(
        {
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
    )

    def setup(self) -> None:
        #: Number of times each operation reached the (simulated) provider.
        self.calls: Counter[Operation] = Counter()
        #: Number of simulated paid label purchases.
        self.external_charges = 0
        self._quotes: dict[str, RateQuote] = {}
        self._purchases: dict[str, _Purchase] = {}
        self._intents: dict[str, str] = {}

    @property
    def fake_settings(self) -> FakeShippingSettings:
        if not isinstance(self.settings, FakeShippingSettings):  # pragma: no cover
            raise ConfigurationError("unexpected settings type", code="settings_type")
        return self.settings

    # -- helpers -------------------------------------------------------------------------------

    def _ref(self, external_id: str) -> ProviderRef:
        i = self.identity
        return ProviderRef(
            provider=i.provider,
            account=i.account,
            environment=i.environment,
            resource="shipment",
            external_id=external_id,
        )

    def _result(self, shipment_id: str, p: _Purchase) -> PurchaseResult:
        i = self.identity
        documents: tuple[ShippingDocument, ...] = ()
        tracking: tuple[TrackingRef, ...] = ()
        if p.status is PurchaseStatus.PURCHASED:
            documents = (
                ShippingDocument(
                    type=DocumentType.LABEL,
                    media_type=FAKE_LABEL_MEDIA_TYPE,
                    content=_FAKE_BANNER + f"shipment={shipment_id}\n".encode(),
                    parcel_index=0,
                    is_test_artifact=True,
                    description="Fake test artifact, not a shipping label",
                ),
            )
            tracking = (
                TrackingRef(
                    provider=i.provider,
                    account=i.account,
                    environment=i.environment,
                    tracking_number="FAKE" + _h(shipment_id)[:12].upper(),
                    carrier="fake-carrier",
                ),
            )
        warnings: tuple[Issue, ...] = ()
        if p.status is PurchaseStatus.FAILED:
            warnings = (
                Issue(
                    code="fake_purchase_failed",
                    message="simulated provider purchase failure",
                    source=IssueSource.PROVIDER,
                ),
            )
        return PurchaseResult(
            ref=self._ref(shipment_id),
            status=p.status,
            quote_id=p.quote.quote_id,
            carrier=p.quote.carrier,
            service=p.quote.service,
            charged=p.quote.total if p.status is PurchaseStatus.PURCHASED else None,
            tracking=tracking,
            documents=documents,
            warnings=warnings,
            reconciliation_ref=self._ref(shipment_id)
            if p.status is not PurchaseStatus.PURCHASED
            else None,
        )

    # -- operations ----------------------------------------------------------------------------

    def quote(self, request: ShipmentRequest) -> QuoteResult:
        if len(request.parcels) != 1:
            raise InvalidRequest(
                "the fake backend supports exactly one parcel",
                provider=self.name,
                operation=Operation.QUOTE,
                code="multi_parcel_unsupported",
            )
        self.calls[Operation.QUOTE] += 1
        s = self.fake_settings
        if s.scenario is FakeScenario.REJECTED:
            raise ProviderRejectedRequest(
                "simulated provider rejection",
                provider=self.name,
                operation=Operation.QUOTE,
                code="fake_rejected",
                issues=(
                    Issue(
                        code="fake_rejected",
                        message="simulated rejection",
                        source=IssueSource.PROVIDER,
                    ),
                ),
            )
        if s.scenario is FakeScenario.NO_RATES:
            return QuoteResult(outcome=QuoteOutcome.NO_SERVICE)

        i = self.identity
        now = self.clock()
        fingerprint = request.fingerprint()
        shipment_id = "fakeshp_" + _h(i.account, fingerprint)[:20]
        services = _SERVICES[:1] if s.scenario is FakeScenario.PARTIAL else _SERVICES
        if s.scenario is FakeScenario.QUOTE_EXPIRED:
            expires = now
        elif s.quote_ttl_seconds is not None:
            expires = now + timedelta(seconds=s.quote_ttl_seconds)
        else:
            expires = None
        quotes = []
        for service, base, dmin, dmax in services:
            transport = (base + Decimal(request.parcels[0].mass_g) * Decimal("0.0035")).quantize(
                Decimal("0.01")
            )
            quote_id = "fakeq_" + _h(i.account, fingerprint, service)[:20]
            quote = RateQuote(
                quote_id=quote_id,
                provider=i.provider,
                account=i.account,
                environment=i.environment,
                request_fingerprint=fingerprint,
                upstream_context={"shipment_id": shipment_id, "rate_id": quote_id},
                carrier="fake-carrier",
                service=service,
                service_code=service.lower(),
                total=Money(amount=transport, currency=s.currency),
                charges=(
                    Charge(
                        kind=ChargeKind.TRANSPORT,
                        amount=Money(amount=transport, currency=s.currency),
                    ),
                ),
                known_exclusions=(ChargeKind.TAX, ChargeKind.DUTY),
                estimated_delivery=DeliveryEstimate(min_days=dmin, max_days=dmax),
                quoted_at=now,
                expires_at=expires,
            )
            self._quotes[quote_id] = quote
            quotes.append(quote)
        if s.scenario is FakeScenario.PARTIAL:
            return QuoteResult(
                outcome=QuoteOutcome.PARTIAL,
                quotes=tuple(quotes),
                diagnostics=(
                    Issue(
                        code="fake_carrier_unavailable",
                        message="simulated: one service failed to rate",
                        severity=Severity.WARNING,
                        source=IssueSource.PROVIDER,
                    ),
                ),
            )
        return QuoteResult(outcome=QuoteOutcome.QUOTED, quotes=tuple(quotes))

    def purchase(
        self, request: ShipmentRequest, quote: RateQuote, *, idempotency_key: str
    ) -> PurchaseResult:
        known = self._quotes.get(quote.quote_id)
        if known is None or known != quote:
            raise QuoteMismatch(
                "quote was not issued by this fake backend instance",
                provider=self.name,
                operation=Operation.PURCHASE,
                code="unknown_quote",
            )
        shipment_id = quote.upstream_context["shipment_id"]
        previous = self._intents.get(idempotency_key)
        if previous is not None:
            p = self._purchases[previous]
            if p.quote.quote_id != quote.quote_id:
                raise InvalidRequest(
                    "idempotency key already used for another purchase intent",
                    provider=self.name,
                    operation=Operation.PURCHASE,
                    code="idempotency_key_reused",
                )
            return self._result(previous, p)  # replay: no new charge

        self.calls[Operation.PURCHASE] += 1
        s = self.fake_settings
        self._intents[idempotency_key] = shipment_id
        if s.scenario is FakeScenario.AMBIGUOUS:
            applied = s.ambiguous_purchase_applied
            self._purchases[shipment_id] = _Purchase(
                quote,
                idempotency_key,
                PurchaseStatus.PURCHASED if applied else PurchaseStatus.FAILED,
            )
            if applied:
                self.external_charges += 1
            raise PurchaseOutcomeUnknown(
                "simulated timeout after sending the purchase",
                provider=self.name,
                operation=Operation.PURCHASE,
                reconciliation_ref=self._ref(shipment_id),
            )
        status = {
            FakeScenario.PENDING: PurchaseStatus.PENDING,
            FakeScenario.PURCHASE_FAILED: PurchaseStatus.FAILED,
        }.get(s.scenario, PurchaseStatus.PURCHASED)
        p = _Purchase(quote, idempotency_key, status)
        self._purchases[shipment_id] = p
        if status is not PurchaseStatus.FAILED:
            self.external_charges += 1
        return self._result(shipment_id, p)

    def get_purchase(self, ref: ProviderRef) -> PurchaseResult:
        self.calls[Operation.GET_PURCHASE] += 1
        p = self._purchases.get(ref.external_id)
        if p is None or ref.resource != "shipment":
            raise ProviderRejectedRequest(
                "unknown purchase reference",
                provider=self.name,
                operation=Operation.GET_PURCHASE,
                code="not_found",
            )
        if p.status is PurchaseStatus.PENDING:
            p.polls += 1
            if p.polls > self.fake_settings.pending_polls:
                p.status = PurchaseStatus.PURCHASED
        return self._result(ref.external_id, p)

    def refund(self, ref: ProviderRef, *, idempotency_key: str) -> RefundResult:
        p = self._purchases.get(ref.external_id)
        if p is None or p.status is not PurchaseStatus.PURCHASED:
            raise ProviderRejectedRequest(
                "nothing to refund for this reference",
                provider=self.name,
                operation=Operation.REFUND,
                code="not_refundable",
            )
        if not p.refunded:
            self.calls[Operation.REFUND] += 1
            p.refunded = True
        return RefundResult(ref=ref, status=RefundStatus.PENDING, provider_status="fake_pending")

    # -- native async (pure in-memory logic, with a cancellation point) ------------------------

    async def aquote(self, request: ShipmentRequest) -> QuoteResult:
        await asyncio.sleep(0)
        return self.quote(request)

    async def apurchase(
        self, request: ShipmentRequest, quote: RateQuote, *, idempotency_key: str
    ) -> PurchaseResult:
        await asyncio.sleep(0)
        return self.purchase(request, quote, idempotency_key=idempotency_key)

    async def aget_purchase(self, ref: ProviderRef) -> PurchaseResult:
        await asyncio.sleep(0)
        return self.get_purchase(ref)

    async def arefund(self, ref: ProviderRef, *, idempotency_key: str) -> RefundResult:
        await asyncio.sleep(0)
        return self.refund(ref, idempotency_key=idempotency_key)
