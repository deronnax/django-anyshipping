"""Typed exception hierarchy.

Exception messages are authored by anyshipping and never contain raw addresses, tokens, HTTP
bodies or document URLs. Provider diagnostics are available as structured ``issues`` (which may
contain provider text and must be treated as potentially sensitive).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from anyshipping.enums import Operation
    from anyshipping.models import Issue, ProviderRef

__all__ = [
    "ConfigurationError",
    "InvalidRequest",
    "OperationOutcomeUnknown",
    "ProviderAuthenticationError",
    "ProviderError",
    "ProviderPermissionError",
    "ProviderProtocolError",
    "ProviderRateLimited",
    "ProviderRejectedRequest",
    "ProviderUnavailable",
    "PurchaseOutcomeUnknown",
    "QuoteExpired",
    "QuoteMismatch",
    "ShippingError",
    "UnsupportedOperation",
    "WebhookAuthenticationError",
]


class ShippingError(Exception):
    """Base class for every anyshipping error."""

    default_code = "shipping_error"

    def __init__(
        self,
        message: str = "",
        *,
        provider: str | None = None,
        operation: Operation | str | None = None,
        code: str | None = None,
        request_id: str | None = None,
        retry_after: float | None = None,
        issues: tuple[Issue, ...] = (),
    ) -> None:
        self.message = message
        self.provider = provider
        self.operation = str(operation) if operation is not None else None
        self.code = code or self.default_code
        self.request_id = request_id
        self.retry_after = retry_after
        self.issues = tuple(issues)
        super().__init__(self.__str__())

    def __str__(self) -> str:
        parts = [self.message or self.code]
        context = []
        if self.provider:
            context.append(f"provider={self.provider}")
        if self.operation:
            context.append(f"operation={self.operation}")
        if self.code and self.message:
            context.append(f"code={self.code}")
        if self.request_id:
            context.append(f"request_id={self.request_id}")
        if self.retry_after is not None:
            context.append(f"retry_after={self.retry_after:g}s")
        if self.issues:
            context.append(f"issues={len(self.issues)}")
        if context:
            parts.append("(" + ", ".join(context) + ")")
        return " ".join(parts)

    def __repr__(self) -> str:
        return (
            f"{type(self).__name__}(code={self.code!r}, provider={self.provider!r}, "
            f"operation={self.operation!r})"
        )


class ConfigurationError(ShippingError):
    """Invalid configuration (DSN, settings, registry, live-mode authorization...)."""

    default_code = "configuration_error"


class UnsupportedOperation(ShippingError):
    """The backend does not implement this operation or feature. Never silently simulated."""

    default_code = "unsupported_operation"


class InvalidRequest(ShippingError):
    """The request violates a universal invariant or a documented provider requirement."""

    default_code = "invalid_request"


class QuoteExpired(ShippingError):
    default_code = "quote_expired"


class QuoteMismatch(ShippingError):
    """The quote is not bound to this request, provider account or environment."""

    default_code = "quote_mismatch"


class ProviderError(ShippingError):
    """Base class for errors reported by, or about, an upstream provider."""

    default_code = "provider_error"


class ProviderAuthenticationError(ProviderError):
    default_code = "provider_authentication_failed"


class ProviderPermissionError(ProviderError):
    default_code = "provider_permission_denied"


class ProviderRejectedRequest(ProviderError):
    """Permanent, authoritative rejection by the provider. Do not retry unchanged."""

    default_code = "provider_rejected_request"


class ProviderRateLimited(ProviderError):
    default_code = "provider_rate_limited"


class ProviderUnavailable(ProviderError):
    """Transient failure where the request is known not to have had an effect, or is a read."""

    default_code = "provider_unavailable"


class ProviderProtocolError(ProviderError):
    """Unexpected/malformed upstream response or contract violation."""

    default_code = "provider_protocol_error"


class OperationOutcomeUnknown(ProviderError):
    """A mutating call may or may not have taken effect upstream.

    Reconcile with the provider's records before any new attempt; never retry blindly.
    """

    default_code = "operation_outcome_unknown"

    def __init__(
        self,
        message: str = "",
        *,
        reconciliation_ref: ProviderRef | None = None,
        provider: str | None = None,
        operation: Operation | str | None = None,
        code: str | None = None,
        request_id: str | None = None,
        retry_after: float | None = None,
        issues: tuple[Issue, ...] = (),
    ) -> None:
        self.reconciliation_ref = reconciliation_ref
        super().__init__(
            message,
            provider=provider,
            operation=operation,
            code=code,
            request_id=request_id,
            retry_after=retry_after,
            issues=issues,
        )


class PurchaseOutcomeUnknown(OperationOutcomeUnknown):
    """A paid purchase may have succeeded. Reconcile (``get_purchase``) or escalate to manual
    review before any new charge attempt."""

    default_code = "purchase_outcome_unknown"


class WebhookAuthenticationError(ShippingError):
    """An inbound webhook request could not be authenticated. Reject it (e.g. HTTP 401)
    without parsing or storing its body."""

    default_code = "webhook_unauthorized"
