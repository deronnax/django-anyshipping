"""Canonical, provider-independent domain model.

All models are immutable Pydantic v2 models (``frozen=True``, ``extra="forbid"``). Collections are
tuples. Optional information is ``None`` when unknown; nothing is invented or defaulted to zero.

Canonical units: mass in **grams** (int), lengths in **millimetres** (int), money as
:class:`decimal.Decimal` with an ISO 4217 currency code.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Annotated, Literal, Self

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    NaiveDatetime,
    StrictInt,
    field_validator,
    model_validator,
)

from anyshipping._iso import ISO_3166_ALPHA2, ISO_4217
from anyshipping.enums import (
    ChargeKind,
    CustomsContents,
    CustomsRestriction,
    DocumentType,
    Environment,
    IssueSource,
    NonDeliveryOption,
    PurchaseStatus,
    QuoteOutcome,
    RefundStatus,
    Severity,
    ShipmentStatus,
)

__all__ = [
    "MAX_DIMENSION_MM",
    "MAX_MASS_G",
    "Address",
    "Charge",
    "CustomsDeclaration",
    "CustomsItem",
    "CustomsNotApplicable",
    "DeliveryEstimate",
    "Dimensions",
    "DocumentLocator",
    "Issue",
    "Money",
    "Parcel",
    "Party",
    "ProviderRef",
    "PurchaseResult",
    "QuoteResult",
    "RateQuote",
    "RefundResult",
    "ServicePreferences",
    "ShipmentRequest",
    "ShippingDocument",
    "TrackingEvent",
    "TrackingRef",
    "TrackingSnapshot",
    "TrackingUpdate",
]

#: Upper bound for a single parcel's mass (1 tonne). Sanity bound only, not a carrier limit.
MAX_MASS_G = 1_000_000
#: Upper bound for a single parcel dimension (10 m). Sanity bound only, not a carrier limit.
MAX_DIMENSION_MM = 10_000

_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_PROVIDER_NAME = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")


def _text(value: str) -> str:
    """Non-blank Unicode text without control characters. The original text is preserved."""
    if not value.strip():
        raise ValueError("must not be blank")
    if _CONTROL_CHARS.search(value):
        raise ValueError("must not contain control characters")
    return value


def _upper_ascii(value: object) -> object:
    if isinstance(value, str) and value.isascii():
        return value.upper()
    return value


def _country(value: str) -> str:
    if value not in ISO_3166_ALPHA2:
        raise ValueError("not an assigned ISO 3166-1 alpha-2 country code")
    return value


def _currency(value: str) -> str:
    if value not in ISO_4217:
        raise ValueError("not a known ISO 4217 currency code")
    return value


def _identifier(value: str) -> str:
    if not _IDENTIFIER.fullmatch(value):
        raise ValueError("must match [A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
    return value


def _provider_name(value: str) -> str:
    if not _PROVIDER_NAME.fullmatch(value):
        raise ValueError("must match [a-z][a-z0-9_-]{0,31}")
    return value


Text = Annotated[str, AfterValidator(_text)]
CountryCode = Annotated[str, BeforeValidator(_upper_ascii), AfterValidator(_country)]
CurrencyCode = Annotated[str, BeforeValidator(_upper_ascii), AfterValidator(_currency)]
Identifier = Annotated[str, AfterValidator(_identifier)]
ProviderName = Annotated[str, AfterValidator(_provider_name)]


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", validate_default=True)


# --------------------------------------------------------------------------------------------
# Diagnostics
# --------------------------------------------------------------------------------------------


class Issue(_Model):
    """A structured validation issue or diagnostic.

    ``message`` may contain provider-supplied text; treat it as potentially sensitive and do not
    expose it to unrelated users. Exception ``str()`` never includes it.
    """

    code: str
    message: str = ""
    severity: Severity = Severity.ERROR
    source: IssueSource = IssueSource.CORE
    field_path: str | None = None


# --------------------------------------------------------------------------------------------
# Parties and addresses
# --------------------------------------------------------------------------------------------


class Address(_Model):
    """An international postal address.

    No field other than ``country_code`` and at least one address line is assumed to exist:
    many countries have no postal codes or administrative areas. Text is preserved verbatim
    (Unicode allowed); anyshipping never rewrites, transliterates or completes an address.
    """

    country_code: CountryCode
    lines: tuple[Text, ...] = Field(min_length=1)
    city: Text | None = None
    """Locality / post town."""
    dependent_locality: Text | None = None
    """Neighbourhood, district or village within the city, where the local format uses one."""
    postal_code: Text | None = None
    administrative_area: Text | None = None
    """State, province, prefecture, region... in the local format (code or name)."""
    residential: bool | None = None


class Party(_Model):
    """A sender or recipient.

    ``phone`` and ``email`` are optional: whether a provider/service *requires* them is a separate
    question answered by the adapter or the provider, never by inventing placeholder values.
    """

    name: Text
    address: Address
    organization: Text | None = None
    phone: Text | None = None
    email: Text | None = None

    @field_validator("email")
    @classmethod
    def _email_shape(cls, value: str | None) -> str | None:
        if value is not None and ("@" not in value or any(c.isspace() for c in value)):
            raise ValueError("does not look like an email address")
        return value


# --------------------------------------------------------------------------------------------
# Money
# --------------------------------------------------------------------------------------------


class Money(_Model):
    """A decimal amount in an ISO 4217 currency.

    Binary floats are rejected: construct from ``str``, ``int`` or :class:`~decimal.Decimal`.
    No quantization is applied (currencies have different minor units). There is deliberately
    no ordering: compare amounts only within the same currency, explicitly.
    """

    amount: Decimal
    currency: CurrencyCode

    @field_validator("amount", mode="before")
    @classmethod
    def _reject_float(cls, value: object) -> object:
        if isinstance(value, bool | float):
            raise ValueError("binary floats are not accepted; pass a str, int or Decimal")
        return value

    @field_validator("amount")
    @classmethod
    def _finite(cls, value: Decimal) -> Decimal:
        if not value.is_finite():
            raise ValueError("amount must be finite")
        return value


class Charge(_Model):
    """One component of a quoted or charged price."""

    kind: ChargeKind
    amount: Money
    description: str | None = None


# --------------------------------------------------------------------------------------------
# Parcels and customs
# --------------------------------------------------------------------------------------------


class Dimensions(_Model):
    """Complete outer dimensions in millimetres (all three are required together)."""

    length_mm: StrictInt = Field(gt=0, le=MAX_DIMENSION_MM)
    width_mm: StrictInt = Field(gt=0, le=MAX_DIMENSION_MM)
    height_mm: StrictInt = Field(gt=0, le=MAX_DIMENSION_MM)


class Parcel(_Model):
    """A single physical parcel.

    ``dimensions`` is optional in the domain model. Whether a service requires dimensions is a
    provider decision; adapters reject requests that lack data they document as required.
    """

    mass_g: StrictInt = Field(gt=0, le=MAX_MASS_G)
    dimensions: Dimensions | None = None
    reference: Text | None = None


class CustomsItem(_Model):
    """One declared line. Values are the shipper's accurate declaration; nothing is inferred."""

    description: Text
    quantity: StrictInt = Field(gt=0)
    unit_value: Money
    unit_mass_g: StrictInt | None = Field(default=None, gt=0)
    origin_country: CountryCode | None = None
    hs_code: Text | None = None
    sku: Text | None = None


class CustomsDeclaration(_Model):
    """A customs declaration supplied by the shipper."""

    kind: Literal["declaration"] = "declaration"
    contents: CustomsContents
    contents_explanation: Text | None = None
    items: tuple[CustomsItem, ...] = Field(min_length=1)
    certify: bool = False
    signer: Text | None = None
    non_delivery: NonDeliveryOption | None = None
    restriction: CustomsRestriction | None = None
    restriction_comments: Text | None = None
    export_filing_reference: Text | None = None
    """Export filing / exemption reference (e.g. a US EEI/ITN or exemption citation)."""
    incoterm: Text | None = None
    invoice_number: Text | None = None

    @model_validator(mode="after")
    def _consistency(self) -> Self:
        if self.contents is CustomsContents.OTHER and self.contents_explanation is None:
            raise ValueError("contents_explanation is required when contents is 'other'")
        if self.certify and self.signer is None:
            raise ValueError("signer is required when certify is true")
        if (
            self.restriction not in (None, CustomsRestriction.NONE)
            and self.restriction_comments is None
        ):
            raise ValueError("restriction_comments is required for this restriction")
        return self


class CustomsNotApplicable(_Model):
    """Explicit statement by the host that no customs declaration applies.

    This is distinct from ``customs=None`` which means *unknown*.
    """

    kind: Literal["not_applicable"] = "not_applicable"
    reason: Text | None = None


# --------------------------------------------------------------------------------------------
# Requests
# --------------------------------------------------------------------------------------------


class ServicePreferences(_Model):
    """Optional filters on display identifiers (Karrio's ``RateRequest.services`` equivalent).

    The client applies them after quoting, with a diagnostic per excluded quote; they never
    trigger an automatic purchase or a fallback to another provider.
    """

    carriers: tuple[Text, ...] = ()
    services: tuple[Text, ...] = ()


class ShipmentRequest(_Model):
    """Everything needed to quote and later purchase one shipment."""

    sender: Party
    recipient: Party
    parcels: tuple[Parcel, ...] = Field(min_length=1)
    customs: (
        Annotated[CustomsDeclaration | CustomsNotApplicable, Field(discriminator="kind")] | None
    ) = None
    """``None`` = unknown; ``CustomsNotApplicable`` = host states none applies."""
    customer_reference: Text | None = None
    service_preferences: ServicePreferences = ServicePreferences()
    authorization_reference: Text | None = None
    """Host-owned reference to the authorization/consent for this shipment (opaque)."""
    metadata: Mapping[str, str] = Field(default_factory=dict)
    """Host bookkeeping; excluded from :meth:`fingerprint` and never sent to providers."""

    @property
    def is_cross_border(self) -> bool:
        return self.sender.address.country_code != self.recipient.address.country_code

    def fingerprint(self) -> str:
        """Deterministic identity of the request (excluding ``metadata``).

        SHA-256 over canonical JSON (sorted keys, decimals as strings). Contains no raw PII.
        """
        data = self.model_dump(mode="json", exclude={"metadata"})
        canonical = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------------------------
# Provider references and quotes
# --------------------------------------------------------------------------------------------


class ProviderRef(_Model):
    """Provider-issued reference, scoped to provider, account alias and environment.

    ``external_id`` is opaque: never parse it for business meaning.
    """

    provider: ProviderName
    account: Identifier
    environment: Environment
    resource: Identifier
    """Kind of upstream object, e.g. ``shipment`` (EasyPost) or ``transaction`` (Shippo)."""
    external_id: Text


class DeliveryEstimate(_Model):
    """Provider estimate; never a promise or proof of delivery."""

    min_days: StrictInt | None = Field(default=None, ge=0)
    max_days: StrictInt | None = Field(default=None, ge=0)
    estimated_date: date | None = None
    guaranteed: bool | None = None


class RateQuote(_Model):
    """A quote bound to one exact request, provider account and environment.

    A ``RateQuote`` received from an untrusted party (e.g. a browser) never authorizes a purchase:
    hosts must reload their own server-side copy.
    """

    quote_id: Text
    provider: ProviderName
    account: Identifier
    environment: Environment
    request_fingerprint: str
    upstream_context: Mapping[str, str] = Field(default_factory=dict)
    """Opaque upstream purchase context (e.g. shipment id + rate id). Adapter-private."""
    carrier: str | None = None
    service: str | None = None
    service_code: str | None = None
    total: Money
    charges: tuple[Charge, ...] = ()
    known_inclusions: tuple[ChargeKind, ...] = ()
    known_exclusions: tuple[ChargeKind, ...] = ()
    estimated_delivery: DeliveryEstimate | None = None
    quoted_at: AwareDatetime
    expires_at: AwareDatetime | None = None
    warnings: tuple[Issue, ...] = ()


class QuoteResult(_Model):
    outcome: QuoteOutcome
    quotes: tuple[RateQuote, ...] = ()
    diagnostics: tuple[Issue, ...] = ()

    @model_validator(mode="after")
    def _consistency(self) -> Self:
        if self.outcome is QuoteOutcome.NO_SERVICE and self.quotes:
            raise ValueError("NO_SERVICE results cannot contain quotes")
        if self.outcome is not QuoteOutcome.NO_SERVICE and not self.quotes:
            raise ValueError(f"{self.outcome.value} results require at least one quote")
        if self.outcome is QuoteOutcome.PARTIAL and not self.diagnostics:
            raise ValueError("PARTIAL results require at least one diagnostic")
        return self


# --------------------------------------------------------------------------------------------
# Documents, purchases, refunds
# --------------------------------------------------------------------------------------------


class DocumentLocator(_Model):
    """A provider-hosted document location (often a private, expiring, signed URL).

    The URL is excluded from ``repr`` and never placed in exception messages. anyshipping does
    not fetch it unless explicitly asked through an allow-listed fetcher.
    """

    url: str = Field(repr=False)
    expires_at: AwareDatetime | None = None


class ShippingDocument(_Model):
    model_config = ConfigDict(
        frozen=True, extra="forbid", ser_json_bytes="base64", val_json_bytes="base64"
    )

    type: DocumentType
    media_type: str
    content: bytes | None = Field(default=None, repr=False)
    locator: DocumentLocator | None = None
    parcel_index: StrictInt | None = Field(default=None, ge=0)
    description: str | None = None
    is_test_artifact: bool = False
    """True for fake/test documents that must never be used to ship anything."""

    @model_validator(mode="after")
    def _has_payload(self) -> Self:
        if self.content is None and self.locator is None:
            raise ValueError("a document needs inline content or a locator")
        return self


class TrackingRef(_Model):
    """Reference to tracking information, scoped to a provider account.

    A tracking number is not globally unique: it is always paired with a provider (and,
    when known, a carrier).
    """

    provider: ProviderName
    account: Identifier
    environment: Environment
    tracker_id: Text | None = None
    tracking_number: Text | None = None
    carrier: Text | None = None

    @model_validator(mode="after")
    def _has_key(self) -> Self:
        if self.tracker_id is None and self.tracking_number is None:
            raise ValueError("tracker_id or tracking_number is required")
        return self


class PurchaseResult(_Model):
    ref: ProviderRef
    status: PurchaseStatus
    quote_id: str | None = None
    carrier: str | None = None
    service: str | None = None
    charged: Money | None = None
    """Actual charged amount when the provider reports it; ``None`` when unknown."""
    tracking: tuple[TrackingRef, ...] = ()
    documents: tuple[ShippingDocument, ...] = ()
    warnings: tuple[Issue, ...] = ()
    reconciliation_ref: ProviderRef | None = None

    @model_validator(mode="after")
    def _no_empty_success(self) -> Self:
        if self.status is PurchaseStatus.PURCHASED and not any(
            d.type is DocumentType.LABEL for d in self.documents
        ):
            raise ValueError("a PURCHASED result must carry at least one label document")
        return self


class RefundResult(_Model):
    ref: ProviderRef
    status: RefundStatus
    provider_status: str | None = None
    warnings: tuple[Issue, ...] = ()


# --------------------------------------------------------------------------------------------
# Tracking
# --------------------------------------------------------------------------------------------


class TrackingEvent(_Model):
    """One tracking event.

    ``occurred_at`` is set only when the provider gave an offset/UTC timestamp. Otherwise the
    carrier-local timestamp (or date) is kept in ``occurred_local``; no offset is invented.
    """

    status: ShipmentStatus
    provider_status_code: str | None = None
    description: str | None = None
    location: str | None = None
    occurred_at: AwareDatetime | None = None
    occurred_local: NaiveDatetime | date | None = None
    observed_at: AwareDatetime | None = None
    event_id: str | None = None
    sequence: StrictInt | None = None
    """Provider ordering hint, oldest = smallest."""

    @model_validator(mode="after")
    def _single_time(self) -> Self:
        if self.occurred_at is not None and self.occurred_local is not None:
            raise ValueError("set occurred_at or occurred_local, not both")
        return self


class TrackingSnapshot(_Model):
    ref: TrackingRef
    status: ShipmentStatus
    provider_status_code: str | None = None
    events: tuple[TrackingEvent, ...] = ()
    """Deduplicated events, oldest first when ordering is known (see docs)."""
    estimated_delivery: date | None = None
    retrieved_at: AwareDatetime
    warnings: tuple[Issue, ...] = ()


class TrackingUpdate(_Model):
    """A tracking update pushed by a provider (webhook message), after verification.

    Unlike :class:`TrackingSnapshot`, an update is *partial*: ``events`` holds only the events
    carried by this message. Messages may arrive late, out of order or more than once, so the
    host merges them into its own records idempotently (by ``event_id`` / ``message_id``).
    """

    ref: TrackingRef
    topic: str
    """Provider message topic, kept verbatim (e.g. Ship24 ``tracking/events``)."""
    message_id: str | None = None
    """Provider message identifier; retries of the same message reuse it."""
    generated_at: AwareDatetime | None = None
    status: ShipmentStatus | None = None
    """Shipment status stated by this message; ``None`` when the message states none."""
    provider_status_code: str | None = None
    events: tuple[TrackingEvent, ...] = ()
    received_at: AwareDatetime
    warnings: tuple[Issue, ...] = ()


def utc(dt: datetime) -> datetime:
    """Return an aware datetime converted to UTC (raises on naive input)."""
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("naive datetime: refusing to invent an offset")
    return dt.astimezone(UTC)
