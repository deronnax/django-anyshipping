"""Enumerations used by the public domain model.

All enums are :class:`enum.StrEnum` so that their values serialize as stable strings.
"""

from __future__ import annotations

from enum import StrEnum

__all__ = [
    "ChargeKind",
    "CustomsContents",
    "CustomsRestriction",
    "DocumentType",
    "Environment",
    "IssueSource",
    "Knowledge",
    "NonDeliveryOption",
    "Operation",
    "PurchaseStatus",
    "QuoteOutcome",
    "RefundStatus",
    "Severity",
    "ShipmentStatus",
]


class Environment(StrEnum):
    """Provider environment an account operates in.

    ``TEST`` is the default everywhere. ``LIVE`` must be requested explicitly in the DSN *and*
    authorized by the host (``allow_live=True``) before any paid operation is attempted.
    """

    TEST = "test"
    LIVE = "live"


class Knowledge(StrEnum):
    """Tri-state knowledge. ``UNKNOWN`` is never treated as ``SUPPORTED``."""

    SUPPORTED = "supported"
    UNSUPPORTED = "unsupported"
    UNKNOWN = "unknown"


class Operation(StrEnum):
    """Operations and features an adapter may implement (static capabilities)."""

    QUOTE = "quote"
    PURCHASE = "purchase"
    GET_PURCHASE = "get_purchase"
    REFUND = "refund"
    FETCH_DOCUMENT = "fetch_document"
    MULTI_PARCEL = "multi_parcel"
    CUSTOMS = "customs"
    PICKUP = "pickup"
    ADDRESS_VALIDATION = "address_validation"
    TRACK = "track"
    TRACK_BY_NUMBER = "track_by_number"
    REGISTER_TRACKER = "register_tracker"
    WEBHOOK_VERIFICATION = "webhook_verification"


class QuoteOutcome(StrEnum):
    """Outcome of a successful quote call.

    Invalid requests and upstream failures are *not* outcomes: they raise typed exceptions.
    """

    QUOTED = "quoted"
    """At least one quote and no diagnostics about missing services."""
    PARTIAL = "partial"
    """At least one quote, plus diagnostics (e.g. some carriers failed to rate)."""
    NO_SERVICE = "no_service"
    """The provider answered successfully but offered no service for this request."""


class PurchaseStatus(StrEnum):
    """Lifecycle of a label purchase. ``PURCHASED`` does not mean the parcel was accepted."""

    PENDING = "pending"
    PURCHASED = "purchased"
    FAILED = "failed"
    """The provider confirmed that no label was purchased."""
    UNKNOWN_OUTCOME = "unknown_outcome"
    """The outcome could not be determined safely; reconcile before any new purchase attempt."""


class ShipmentStatus(StrEnum):
    """Normalized physical shipment status.

    The vocabulary is a superset of Karrio's ``TrackingStatus`` (see
    :mod:`anyshipping.compat.karrio`) plus ``PRE_TRANSIT`` and ``EXCEPTION``. Unknown provider
    codes always map to ``UNKNOWN``, never to a terminal state.
    """

    UNKNOWN = "unknown"
    PRE_TRANSIT = "pre_transit"
    PICKED_UP = "picked_up"
    IN_TRANSIT = "in_transit"
    ON_HOLD = "on_hold"
    DELIVERY_DELAYED = "delivery_delayed"
    OUT_FOR_DELIVERY = "out_for_delivery"
    READY_FOR_PICKUP = "ready_for_pickup"
    DELIVERY_FAILED = "delivery_failed"
    DELIVERED = "delivered"
    EXCEPTION = "exception"
    RETURN_TO_SENDER = "return_to_sender"
    CANCELLED = "cancelled"


class RefundStatus(StrEnum):
    """Refund (postage void) status. A refund is never a guaranteed reversal of a charge."""

    REQUESTED = "requested"
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    UNKNOWN = "unknown"


class DocumentType(StrEnum):
    LABEL = "label"
    CUSTOMS_DECLARATION = "customs_declaration"
    INVOICE = "invoice"
    OTHER = "other"


class ChargeKind(StrEnum):
    """Charge categories kept distinct; an unknown component is absent, never zero."""

    TRANSPORT = "transport"
    SURCHARGE = "surcharge"
    FUEL = "fuel"
    INSURANCE = "insurance"
    TAX = "tax"
    DUTY = "duty"
    FEE = "fee"
    OTHER = "other"


class Severity(StrEnum):
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


class IssueSource(StrEnum):
    CORE = "core"
    """Universal invariant checked by anyshipping itself."""
    ADAPTER = "adapter"
    """Documented provider requirement checked locally by the adapter."""
    PROVIDER = "provider"
    """Authoritative diagnostic returned by the provider."""


class CustomsContents(StrEnum):
    MERCHANDISE = "merchandise"
    GIFT = "gift"
    DOCUMENTS = "documents"
    SAMPLE = "sample"
    RETURNED_GOODS = "returned_goods"
    HUMANITARIAN_DONATION = "humanitarian_donation"
    OTHER = "other"


class NonDeliveryOption(StrEnum):
    RETURN = "return"
    ABANDON = "abandon"


class CustomsRestriction(StrEnum):
    NONE = "none"
    QUARANTINE = "quarantine"
    SANITARY_PHYTOSANITARY_INSPECTION = "sanitary_phytosanitary_inspection"
    OTHER = "other"
