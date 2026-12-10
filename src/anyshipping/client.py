"""Public facades: :class:`ShippingClient` and :class:`TrackingClient`.

Each facade wraps one backend instance (one provider account) and exposes Django-style sync and
async method pairs (``quote`` / ``aquote``...). Facades validate generic invariants only:

* quotes, references and results are bound to this provider, account and environment;
* a quote is bound to the exact request (fingerprint) and must not be expired;
* live-mode paid operations require explicit host authorization;
* purchases and refunds are never retried and never fall back to another provider.

They contain no provider-specific logic.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import timedelta
from types import TracebackType
from typing import TYPE_CHECKING, Any, Self

from anyshipping._backend import Backend, BackendIdentity, Clock
from anyshipping.backends.base import ShippingBackend
from anyshipping.capabilities import AsyncSupport, Capabilities
from anyshipping.config import (
    BackendConfig,
    SecretResolver,
    parse_dsn,
    validate_settings,
)
from anyshipping.enums import (
    Environment,
    IssueSource,
    Operation,
    QuoteOutcome,
    Severity,
)
from anyshipping.errors import (
    ConfigurationError,
    InvalidRequest,
    ProviderProtocolError,
    QuoteExpired,
    QuoteMismatch,
    UnsupportedOperation,
)
from anyshipping.models import (
    Issue,
    ProviderRef,
    PurchaseResult,
    QuoteResult,
    RateQuote,
    RefundResult,
    ShipmentRequest,
    TrackingRef,
    TrackingSnapshot,
    TrackingUpdate,
)
from anyshipping.registry import Registry
from anyshipping.tracking.base import TrackingBackend

if TYPE_CHECKING:
    import httpx

__all__ = ["ShippingClient", "TrackingClient", "create_backend", "select_quote"]

_IDEMPOTENCY_KEY = re.compile(r"[\x21-\x7e]{8,255}")


def create_backend(
    kind: str,
    dsn: str,
    *,
    options: Mapping[str, Any] | None = None,
    allow_live: bool = False,
    quote_max_age: timedelta | None = None,
    registry: Registry | None = None,
    secret_resolver: SecretResolver | None = None,
    http_client: httpx.Client | None = None,
    async_http_client: httpx.AsyncClient | None = None,
    clock: Clock | None = None,
) -> Backend:
    """Parse the DSN, resolve the backend class, validate settings and construct it."""
    if kind not in ("shipping", "tracking"):
        raise ConfigurationError("kind must be 'shipping' or 'tracking'")
    config = BackendConfig(
        dsn=parse_dsn(dsn),
        options=dict(options or {}),
        allow_live=allow_live,
        quote_max_age=quote_max_age,
    )
    registry = registry or Registry(kind)  # type: ignore[arg-type]
    if registry.kind != kind:
        raise ConfigurationError("registry kind mismatch", code="registry_kind")
    cls = registry.load(config.dsn.scheme)
    settings = validate_settings(cls.Settings, config, secret_resolver=secret_resolver)
    return cls(
        config=config,
        settings=settings,
        http_client=http_client,
        async_http_client=async_http_client,
        clock=clock,
    )


def select_quote(
    result: QuoteResult,
    *,
    carrier: str | None = None,
    service: str | None = None,
    quote_id: str | None = None,
) -> RateQuote:
    """Explicitly select exactly one quote by identifiers (never by price or speed).

    This is the explicit replacement for Karrio's ``Shipment.create(service=...)`` which selected
    and bought in one call. Raises :class:`InvalidRequest` when zero or several quotes match.
    """
    if carrier is None and service is None and quote_id is None:
        raise InvalidRequest("give at least one selection criterion", code="no_selection")
    matches = [
        q
        for q in result.quotes
        if (quote_id is None or q.quote_id == quote_id)
        and (carrier is None or q.carrier == carrier)
        and (service is None or service in (q.service, q.service_code))
    ]
    if len(matches) != 1:
        raise InvalidRequest(
            "selection matched no quote" if not matches else "selection matched several quotes",
            code="selection_not_found" if not matches else "selection_ambiguous",
        )
    return matches[0]


class _Facade:
    _backend: Backend

    def __init__(self, backend: Backend, *, clock: Clock | None = None) -> None:
        self._backend = backend
        self._clock: Clock = clock or backend.clock

    @property
    def identity(self) -> BackendIdentity:
        return self._backend.identity

    @property
    def capabilities(self) -> Capabilities:
        return self._backend.capabilities

    @property
    def async_support(self) -> AsyncSupport:
        return self._backend.async_support

    @property
    def backend(self) -> Backend:
        return self._backend

    def _check_identity(self, provider: str, account: str, environment: Environment) -> None:
        i = self.identity
        if (provider, account, environment) != (i.provider, i.account, i.environment):
            raise QuoteMismatch(
                "reference belongs to another provider, account or environment",
                provider=i.provider,
                code="identity_mismatch",
            )

    def _require(self, operation: Operation) -> None:
        if not self.capabilities.supports(operation):
            raise UnsupportedOperation(
                f"'{operation.value}' is not supported by this backend",
                provider=self.identity.provider,
                operation=operation,
            )

    def close(self) -> None:
        self._backend.close()

    async def aclose(self) -> None:
        await self._backend.aclose()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    def __repr__(self) -> str:
        i = self.identity
        return f"<{type(self).__name__} {i.provider}://{i.account} ({i.environment.value})>"


class ShippingClient(_Facade):
    """Quote, explicitly purchase, reconcile and refund through one provider account.

    Resource ownership: HTTP clients created by the backend are owned and closed by
    :meth:`close` / :meth:`aclose`; injected ``http_client`` / ``async_http_client`` objects are
    never closed. A client is not thread-safe; create one per thread / task / event loop.
    """

    _backend: ShippingBackend

    def __init__(self, backend: ShippingBackend, *, clock: Clock | None = None) -> None:
        if not isinstance(backend, ShippingBackend):
            raise ConfigurationError("not a shipping backend", code="invalid_backend_kind")
        super().__init__(backend, clock=clock)

    @classmethod
    def from_dsn(
        cls,
        dsn: str,
        *,
        options: Mapping[str, Any] | None = None,
        allow_live: bool = False,
        quote_max_age: timedelta | None = None,
        registry: Registry | None = None,
        secret_resolver: SecretResolver | None = None,
        http_client: httpx.Client | None = None,
        async_http_client: httpx.AsyncClient | None = None,
        clock: Clock | None = None,
    ) -> ShippingClient:
        backend = create_backend(
            "shipping",
            dsn,
            options=options,
            allow_live=allow_live,
            quote_max_age=quote_max_age,
            registry=registry,
            secret_resolver=secret_resolver,
            http_client=http_client,
            async_http_client=async_http_client,
            clock=clock,
        )
        if not isinstance(backend, ShippingBackend):  # pragma: no cover - registry checks kind
            raise ConfigurationError("not a shipping backend", code="invalid_backend_kind")
        return cls(backend, clock=clock)

    # -- validation helpers (shared by sync and async paths) ---------------------------------

    def _check_quote_result(self, request: ShipmentRequest, result: QuoteResult) -> QuoteResult:
        fingerprint = request.fingerprint()
        for q in result.quotes:
            i = self.identity
            if (q.provider, q.account, q.environment) != (i.provider, i.account, i.environment):
                raise ProviderProtocolError(
                    "backend returned a quote for another identity",
                    provider=i.provider,
                    operation=Operation.QUOTE,
                    code="backend_identity_violation",
                )
            if q.request_fingerprint != fingerprint:
                raise ProviderProtocolError(
                    "backend returned a quote not bound to the request",
                    provider=i.provider,
                    operation=Operation.QUOTE,
                    code="backend_binding_violation",
                )
        return self._apply_preferences(request, result)

    def _apply_preferences(self, request: ShipmentRequest, result: QuoteResult) -> QuoteResult:
        prefs = request.service_preferences
        if not prefs.carriers and not prefs.services:
            return result
        kept: list[RateQuote] = []
        diagnostics = list(result.diagnostics)
        for q in result.quotes:
            ok_carrier = not prefs.carriers or q.carrier in prefs.carriers
            ok_service = not prefs.services or (
                q.service in prefs.services or q.service_code in prefs.services
            )
            if ok_carrier and ok_service:
                kept.append(q)
            else:
                diagnostics.append(
                    Issue(
                        code="excluded_by_preference",
                        message=f"quote {q.quote_id} excluded by service preferences",
                        severity=Severity.INFO,
                        source=IssueSource.CORE,
                    )
                )
        if not kept:
            outcome = QuoteOutcome.NO_SERVICE
        elif result.outcome is QuoteOutcome.PARTIAL:
            outcome = QuoteOutcome.PARTIAL
        else:
            outcome = QuoteOutcome.QUOTED
        return QuoteResult(outcome=outcome, quotes=tuple(kept), diagnostics=tuple(diagnostics))

    def _check_purchase_inputs(
        self, request: ShipmentRequest, quote: RateQuote, idempotency_key: str
    ) -> None:
        self._require(Operation.PURCHASE)
        self._check_identity(quote.provider, quote.account, quote.environment)
        if quote.request_fingerprint != request.fingerprint():
            raise QuoteMismatch(
                "quote is not bound to this request",
                provider=self.identity.provider,
                operation=Operation.PURCHASE,
                code="request_mismatch",
            )
        now = self._clock()
        if quote.expires_at is not None and now >= quote.expires_at:
            raise QuoteExpired(
                "quote has expired", provider=self.identity.provider, operation=Operation.PURCHASE
            )
        max_age = self._backend.config.quote_max_age
        if max_age is not None and now - quote.quoted_at >= max_age:
            raise QuoteExpired(
                "quote is older than the configured maximum age",
                provider=self.identity.provider,
                operation=Operation.PURCHASE,
                code="quote_too_old",
            )
        _check_idempotency_key(idempotency_key)
        self._check_live()

    def _check_live(self) -> None:
        if self.identity.environment is Environment.LIVE and not self._backend.config.allow_live:
            raise ConfigurationError(  # pragma: no cover - BackendConfig already enforces it
                "live operation not authorized", code="live_not_authorized"
            )

    def _check_purchase_result(self, result: PurchaseResult) -> PurchaseResult:
        ref = result.ref
        try:
            self._check_identity(ref.provider, ref.account, ref.environment)
        except QuoteMismatch:
            raise ProviderProtocolError(
                "backend returned a reference for another identity",
                provider=self.identity.provider,
                code="backend_identity_violation",
            ) from None
        return result

    # -- operations ------------------------------------------------------------------------------

    def quote(self, request: ShipmentRequest) -> QuoteResult:
        """Request quotes. May create non-purchased upstream objects; never buys a label."""
        self._require(Operation.QUOTE)
        return self._check_quote_result(request, self._backend.quote(request))

    async def aquote(self, request: ShipmentRequest) -> QuoteResult:
        self._require(Operation.QUOTE)
        return self._check_quote_result(request, await self._backend.aquote(request))

    def purchase(
        self, request: ShipmentRequest, quote: RateQuote, *, idempotency_key: str
    ) -> PurchaseResult:
        """Purchase exactly the explicitly selected quote, once.

        The host must have persisted its purchase intent (bound to ``idempotency_key``) before
        calling. On :class:`~anyshipping.errors.PurchaseOutcomeUnknown`, reconcile with
        :meth:`get_purchase` before any new attempt.
        """
        self._check_purchase_inputs(request, quote, idempotency_key)
        result = self._backend.purchase(request, quote, idempotency_key=idempotency_key)
        return self._check_purchase_result(result)

    async def apurchase(
        self, request: ShipmentRequest, quote: RateQuote, *, idempotency_key: str
    ) -> PurchaseResult:
        """Async :meth:`purchase`. If the awaiting task is cancelled, treat the outcome as
        unknown and reconcile."""
        self._check_purchase_inputs(request, quote, idempotency_key)
        result = await self._backend.apurchase(request, quote, idempotency_key=idempotency_key)
        return self._check_purchase_result(result)

    def _check_ref(self, ref: ProviderRef, operation: Operation) -> None:
        self._require(operation)
        self._check_identity(ref.provider, ref.account, ref.environment)

    def get_purchase(self, ref: ProviderRef) -> PurchaseResult:
        """Read the current purchase state (the documented reconciliation method)."""
        self._check_ref(ref, Operation.GET_PURCHASE)
        return self._check_purchase_result(self._backend.get_purchase(ref))

    async def aget_purchase(self, ref: ProviderRef) -> PurchaseResult:
        self._check_ref(ref, Operation.GET_PURCHASE)
        return self._check_purchase_result(await self._backend.aget_purchase(ref))

    def refund(self, ref: ProviderRef, *, idempotency_key: str) -> RefundResult:
        """Request a refund/void of unused postage. Not a guaranteed reversal of a charge."""
        self._check_ref(ref, Operation.REFUND)
        _check_idempotency_key(idempotency_key)
        self._check_live()
        return self._backend.refund(ref, idempotency_key=idempotency_key)

    async def arefund(self, ref: ProviderRef, *, idempotency_key: str) -> RefundResult:
        self._check_ref(ref, Operation.REFUND)
        _check_idempotency_key(idempotency_key)
        self._check_live()
        return await self._backend.arefund(ref, idempotency_key=idempotency_key)


class TrackingClient(_Facade):
    """Read shipment status through one tracking provider account."""

    _backend: TrackingBackend

    def __init__(self, backend: TrackingBackend, *, clock: Clock | None = None) -> None:
        if not isinstance(backend, TrackingBackend):
            raise ConfigurationError("not a tracking backend", code="invalid_backend_kind")
        super().__init__(backend, clock=clock)

    @classmethod
    def from_dsn(
        cls,
        dsn: str,
        *,
        options: Mapping[str, Any] | None = None,
        allow_live: bool = False,
        registry: Registry | None = None,
        secret_resolver: SecretResolver | None = None,
        http_client: httpx.Client | None = None,
        async_http_client: httpx.AsyncClient | None = None,
        clock: Clock | None = None,
    ) -> TrackingClient:
        backend = create_backend(
            "tracking",
            dsn,
            options=options,
            allow_live=allow_live,
            registry=registry,
            secret_resolver=secret_resolver,
            http_client=http_client,
            async_http_client=async_http_client,
            clock=clock,
        )
        if not isinstance(backend, TrackingBackend):  # pragma: no cover - registry checks kind
            raise ConfigurationError("not a tracking backend", code="invalid_backend_kind")
        return cls(backend, clock=clock)

    def _check_result_ref(self, ref: TrackingRef, what: str) -> None:
        try:
            self._check_identity(ref.provider, ref.account, ref.environment)
        except QuoteMismatch:
            raise ProviderProtocolError(
                f"backend returned {what} for another identity",
                provider=self.identity.provider,
                code="backend_identity_violation",
            ) from None

    def _check_snapshot(self, snapshot: TrackingSnapshot) -> TrackingSnapshot:
        self._check_result_ref(snapshot.ref, "a snapshot")
        return snapshot

    def _pre(self, ref: TrackingRef) -> None:
        self._check_identity(ref.provider, ref.account, ref.environment)
        if ref.tracker_id is None:
            self._require(Operation.TRACK_BY_NUMBER)
        else:
            self._require(Operation.TRACK)

    def get_status(self, ref: TrackingRef) -> TrackingSnapshot:
        """Read-only status. Never registers a tracker implicitly."""
        self._pre(ref)
        return self._check_snapshot(self._backend.get_status(ref))

    async def aget_status(self, ref: TrackingRef) -> TrackingSnapshot:
        self._pre(ref)
        return self._check_snapshot(await self._backend.aget_status(ref))

    def register_tracker(
        self, tracking_number: str, *, carrier: str | None = None, idempotency_key: str
    ) -> TrackingRef:
        """Explicitly create a provider tracker (may consume paid quota)."""
        self._require(Operation.REGISTER_TRACKER)
        _check_idempotency_key(idempotency_key)
        return self._backend.register_tracker(
            tracking_number, carrier=carrier, idempotency_key=idempotency_key
        )

    async def aregister_tracker(
        self, tracking_number: str, *, carrier: str | None = None, idempotency_key: str
    ) -> TrackingRef:
        self._require(Operation.REGISTER_TRACKER)
        _check_idempotency_key(idempotency_key)
        return await self._backend.aregister_tracker(
            tracking_number, carrier=carrier, idempotency_key=idempotency_key
        )

    def receive_webhook(
        self, headers: Mapping[str, str], body: bytes
    ) -> tuple[TrackingUpdate, ...]:
        """Authenticate, then parse, one inbound webhook request.

        Raises :class:`~anyshipping.errors.WebhookAuthenticationError` before the body is
        parsed when authentication fails. Pure computation without I/O, so it is also safe to
        call from async views. Persisting and deduplicating updates is the host's job.
        """
        self._require(Operation.WEBHOOK_VERIFICATION)
        self._backend.verify_webhook(headers)
        updates = self._backend.parse_webhook(body)
        for update in updates:
            self._check_result_ref(update.ref, "an update")
        return updates


def _check_idempotency_key(key: object) -> None:
    if not isinstance(key, str) or not _IDEMPOTENCY_KEY.fullmatch(key):
        raise InvalidRequest(
            "idempotency_key must be 8-255 printable ASCII characters without spaces",
            code="invalid_idempotency_key",
        )
