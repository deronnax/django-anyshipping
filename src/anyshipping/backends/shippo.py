"""Shippo adapter - EXPERIMENTAL, fixture-validated only, not production-ready.

Exists to validate the abstraction against a differently shaped API: Shippo separates the
*shipment* (with rates) from the *transaction* (the label purchase), and transactions may be
asynchronous (``QUEUED`` / ``WAITING``). See ``docs/providers/shippo.md``.
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from typing import ClassVar

from pydantic import SecretStr

from anyshipping._adapter import (
    as_decimal,
    as_dict,
    as_int,
    as_list,
    as_str,
    opt_str,
    parse_iso_date,
    unsupported_field,
)
from anyshipping.backends.base import HttpShippingBackend
from anyshipping.capabilities import Capabilities
from anyshipping.config import BackendSettings, HttpSettings
from anyshipping.enums import (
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
    InvalidRequest,
    OperationOutcomeUnknown,
    ProviderAuthenticationError,
    ProviderError,
    ProviderPermissionError,
    ProviderProtocolError,
    ProviderRateLimited,
    ProviderRejectedRequest,
    PurchaseOutcomeUnknown,
    QuoteMismatch,
    UnsupportedOperation,
)
from anyshipping.models import (
    CustomsDeclaration,
    DeliveryEstimate,
    DocumentLocator,
    Issue,
    Money,
    Party,
    ProviderRef,
    PurchaseResult,
    QuoteResult,
    RateQuote,
    RefundResult,
    ShipmentRequest,
    ShippingDocument,
    TrackingRef,
)
from anyshipping.transport import (
    Flow,
    HttpRequest,
    HttpResponse,
    parse_json,
    parse_retry_after,
    path_segment,
)

__all__ = ["SHIPPO_API_VERSION", "ShippoBackend", "ShippoSettings"]

_PROVIDER = "shippo"
SHIPPO_API_VERSION = "2018-02-08"
_REFUND = {
    "QUEUED": RefundStatus.PENDING,
    "PENDING": RefundStatus.PENDING,
    "SUCCESS": RefundStatus.APPROVED,
    "ERROR": RefundStatus.REJECTED,
}


def _label_media_type(file_type: str | None) -> str:
    if file_type is None:
        return "application/octet-stream"
    if file_type.startswith("PDF"):
        return "application/pdf"
    if file_type.startswith("PNG"):
        return "image/png"
    if file_type == "ZPLII":
        return "application/x-zpl"
    return "application/octet-stream"


class ShippoSettings(HttpSettings):
    api_token: SecretStr
    """``shippo_test_...`` or ``shippo_live_...`` token; must match the DSN mode."""


class ShippoBackend(HttpShippingBackend):
    name: ClassVar[str] = _PROVIDER
    experimental: ClassVar[bool] = True
    base_url: ClassVar[str] = "https://api.goshippo.com"
    Settings: ClassVar[type[BackendSettings]] = ShippoSettings
    capabilities: ClassVar[Capabilities] = Capabilities(
        {
            Operation.QUOTE: Knowledge.SUPPORTED,
            Operation.PURCHASE: Knowledge.SUPPORTED,
            Operation.GET_PURCHASE: Knowledge.SUPPORTED,
            Operation.REFUND: Knowledge.SUPPORTED,
            Operation.CUSTOMS: Knowledge.UNSUPPORTED,
            Operation.MULTI_PARCEL: Knowledge.UNSUPPORTED,
            Operation.FETCH_DOCUMENT: Knowledge.UNSUPPORTED,
            Operation.PICKUP: Knowledge.UNSUPPORTED,
            Operation.ADDRESS_VALIDATION: Knowledge.UNSUPPORTED,
        }
    )

    def auth_headers(self) -> Mapping[str, str]:
        assert isinstance(self.settings, ShippoSettings)  # noqa: S101 - enforced by registry
        return {"Authorization": f"ShippoToken {self.settings.api_token.get_secret_value()}"}

    def extra_headers(self) -> Mapping[str, str]:
        return {"SHIPPO-API-VERSION": SHIPPO_API_VERSION}

    # -- request mapping -------------------------------------------------------------------------

    def _address(self, party: Party, path: str) -> dict[str, object]:
        a = party.address
        if len(a.lines) > 3:
            raise unsupported_field(_PROVIDER, f"{path}.address.lines[3]", Operation.QUOTE)
        if a.dependent_locality is not None:
            raise unsupported_field(
                _PROVIDER, f"{path}.address.dependent_locality", Operation.QUOTE
            )
        out: dict[str, object] = {"name": party.name, "country": a.country_code}
        for index, line in enumerate(a.lines, start=1):
            out[f"street{index}"] = line
        optional = {
            "company": party.organization,
            "city": a.city,
            "state": a.administrative_area,
            "zip": a.postal_code,
            "phone": party.phone,
            "email": party.email,
            "is_residential": a.residential,
        }
        out.update({k: v for k, v in optional.items() if v is not None})
        return out

    def shipment_body(self, request: ShipmentRequest) -> dict[str, object]:
        if len(request.parcels) != 1:
            raise InvalidRequest(
                "this adapter supports exactly one parcel per shipment",
                provider=_PROVIDER,
                operation=Operation.QUOTE,
                code="multi_parcel_unsupported",
            )
        if isinstance(request.customs, CustomsDeclaration):
            raise UnsupportedOperation(
                "customs declarations are not implemented by the Shippo adapter",
                provider=_PROVIDER,
                operation=Operation.CUSTOMS,
            )
        parcel = request.parcels[0]
        if parcel.dimensions is None:
            raise InvalidRequest(
                "Shippo requires parcel dimensions",
                provider=_PROVIDER,
                operation=Operation.QUOTE,
                code="dimensions_required",
                issues=(
                    Issue(
                        code="dimensions_required",
                        message="Shippo's parcel schema requires length, width and height",
                        field_path="parcels[0].dimensions",
                        source=IssueSource.ADAPTER,
                    ),
                ),
            )
        d = parcel.dimensions
        # Canonical units are sent as-is: Shippo accepts mass_unit "g" and distance_unit "mm".
        body: dict[str, object] = {
            "address_from": self._address(request.sender, "sender"),
            "address_to": self._address(request.recipient, "recipient"),
            "parcels": [
                {
                    "length": str(d.length_mm),
                    "width": str(d.width_mm),
                    "height": str(d.height_mm),
                    "distance_unit": "mm",
                    "weight": str(parcel.mass_g),
                    "mass_unit": "g",
                }
            ],
            "async": False,
        }
        return body

    # -- response mapping ------------------------------------------------------------------------

    def _error(self, resp: HttpResponse, operation: Operation) -> ProviderError:
        issues: list[Issue] = []
        try:
            body = parse_json(resp, provider=_PROVIDER, operation=operation)
        except ProviderProtocolError:
            body = None
        if isinstance(body, Mapping):
            detail = opt_str(body.get("detail"))
            if detail:
                issues.append(Issue(code="detail", message=detail, source=IssueSource.PROVIDER))
            issues.extend(
                Issue(
                    code="field_error",
                    message=v,
                    field_path=str(key),
                    source=IssueSource.PROVIDER,
                )
                for key, value in body.items()
                if key != "detail" and isinstance(value, list)
                for v in value
                if isinstance(v, str)
            )
        cls: type[ProviderError]
        if resp.status == 401:
            cls, message = ProviderAuthenticationError, "authentication failed"
        elif resp.status == 403:
            cls, message = ProviderPermissionError, "operation not permitted"
        elif resp.status == 429:
            cls, message = ProviderRateLimited, "rate limited"
        else:
            cls, message = ProviderRejectedRequest, "request rejected by provider"
        retry_after = (
            parse_retry_after(resp.header("retry-after"), now=time.time())
            if resp.status == 429
            else None
        )
        return cls(
            message,
            provider=_PROVIDER,
            operation=operation,
            code=f"http_{resp.status}",
            request_id=resp.request_id,
            retry_after=retry_after,
            issues=tuple(issues),
        )

    def _ok(self, resp: HttpResponse, operation: Operation) -> Mapping[str, object]:
        if not 200 <= resp.status < 300:
            raise self._error(resp, operation)
        body = as_dict(
            parse_json(resp, provider=_PROVIDER, operation=operation), _PROVIDER, operation, "body"
        )
        expected_test = self.identity.environment.value == "test"
        if body.get("test") is not expected_test:
            raise ProviderProtocolError(
                "response environment does not match the configured mode (wrong token?)",
                provider=_PROVIDER,
                operation=operation,
                code="environment_mismatch",
            )
        return body

    @staticmethod
    def _messages(raw: object, operation: Operation, severity: Severity) -> list[Issue]:
        issues = []
        for entry in as_list(raw, _PROVIDER, operation, "messages"):
            if isinstance(entry, Mapping):
                source = opt_str(entry.get("source"))
                text = opt_str(entry.get("text")) or ""
                issues.append(
                    Issue(
                        code=opt_str(entry.get("code")) or "message",
                        message=f"{source}: {text}" if source else text,
                        severity=severity,
                        source=IssueSource.PROVIDER,
                    )
                )
        return issues

    def _ref(self, transaction_id: str) -> ProviderRef:
        i = self.identity
        return ProviderRef(
            provider=_PROVIDER,
            account=i.account,
            environment=i.environment,
            resource="transaction",
            external_id=transaction_id,
        )

    def _rate(self, raw: object, shipment_id: str, fingerprint: str) -> RateQuote:
        op = Operation.QUOTE
        rate = as_dict(raw, _PROVIDER, op, "rate")
        rate_id = as_str(rate.get("object_id"), _PROVIDER, op, "rate.object_id")
        level = rate.get("servicelevel")
        level = level if isinstance(level, Mapping) else {}
        days = as_int(rate.get("estimated_days"))
        i = self.identity
        return RateQuote(
            quote_id=rate_id,
            provider=_PROVIDER,
            account=i.account,
            environment=i.environment,
            request_fingerprint=fingerprint,
            upstream_context={"shipment_id": shipment_id, "rate_id": rate_id},
            carrier=opt_str(rate.get("provider")),
            service=opt_str(level.get("name")),
            service_code=opt_str(level.get("token")),
            total=Money(
                amount=as_decimal(rate.get("amount"), _PROVIDER, op, "rate.amount"),
                currency=as_str(rate.get("currency"), _PROVIDER, op, "rate.currency"),
            ),
            estimated_delivery=DeliveryEstimate(
                min_days=days, max_days=days, estimated_date=parse_iso_date(rate.get("arrives_by"))
            )
            if days is not None
            else None,
            quoted_at=self.clock(),
            warnings=tuple(self._messages(rate.get("messages"), op, Severity.INFO)),
        )

    def _transaction(
        self, tx: Mapping[str, object], operation: Operation, quote: RateQuote | None = None
    ) -> PurchaseResult:
        tx_id = as_str(tx.get("object_id"), _PROVIDER, operation, "object_id")
        ref = self._ref(tx_id)
        raw_status = opt_str(tx.get("status"))
        warnings = self._messages(tx.get("messages"), operation, Severity.WARNING)
        documents: list[ShippingDocument] = []
        label_url = opt_str(tx.get("label_url"))
        if label_url:
            documents.append(
                ShippingDocument(
                    type=DocumentType.LABEL,
                    media_type=_label_media_type(opt_str(tx.get("label_file_type"))),
                    locator=DocumentLocator(url=label_url),
                    parcel_index=0,
                )
            )
        invoice_url = opt_str(tx.get("commercial_invoice_url"))
        if invoice_url:
            documents.append(
                ShippingDocument(
                    type=DocumentType.INVOICE,
                    media_type="application/pdf",
                    locator=DocumentLocator(url=invoice_url),
                )
            )
        if raw_status == "SUCCESS":
            status = PurchaseStatus.PURCHASED if label_url else PurchaseStatus.UNKNOWN_OUTCOME
        elif raw_status in ("QUEUED", "WAITING"):
            status = PurchaseStatus.PENDING
        elif raw_status == "ERROR":
            status = PurchaseStatus.FAILED
        elif raw_status in ("REFUNDED", "REFUNDPENDING", "REFUNDREJECTED"):
            status = PurchaseStatus.PURCHASED if label_url else PurchaseStatus.UNKNOWN_OUTCOME
            warnings.append(
                Issue(
                    code=f"refund_status_{raw_status.lower()}",
                    message="refund status reported by provider",
                    severity=Severity.INFO,
                    source=IssueSource.PROVIDER,
                )
            )
        else:
            status = PurchaseStatus.UNKNOWN_OUTCOME
            warnings.append(
                Issue(
                    code="unknown_transaction_status",
                    message="unrecognized transaction status; review manually",
                    severity=Severity.WARNING,
                    source=IssueSource.ADAPTER,
                )
            )
        if status is PurchaseStatus.UNKNOWN_OUTCOME and raw_status == "SUCCESS":
            warnings.append(
                Issue(
                    code="no_label_present",
                    message="transaction reported success without a label URL",
                    severity=Severity.WARNING,
                    source=IssueSource.ADAPTER,
                )
            )
        rate_id = opt_str(tx.get("rate"))
        if quote is not None and rate_id != quote.upstream_context.get("rate_id"):
            status = PurchaseStatus.UNKNOWN_OUTCOME
            warnings.append(
                Issue(
                    code="selected_rate_mismatch",
                    message="the transaction rate differs from the selected quote",
                    severity=Severity.ERROR,
                    source=IssueSource.ADAPTER,
                )
            )
        tracking: list[TrackingRef] = []
        number = opt_str(tx.get("tracking_number"))
        if number:
            i = self.identity
            tracking.append(
                TrackingRef(
                    provider=_PROVIDER,
                    account=i.account,
                    environment=i.environment,
                    tracking_number=number,
                    carrier=quote.carrier if quote else None,
                )
            )
        return PurchaseResult(
            ref=ref,
            status=status,
            quote_id=rate_id,
            carrier=quote.carrier if quote else None,
            service=quote.service if quote else None,
            charged=None,
            tracking=tuple(tracking),
            documents=tuple(documents),
            warnings=tuple(warnings),
            reconciliation_ref=None if status is PurchaseStatus.PURCHASED else ref,
        )

    # -- flows -----------------------------------------------------------------------------------

    def quote_flow(self, request: ShipmentRequest) -> Flow[QuoteResult]:
        body = self.shipment_body(request)
        resp = yield HttpRequest(
            "POST", "/shipments/", Operation.QUOTE, json_body=body, mutating=False
        )
        shipment = self._ok(resp, Operation.QUOTE)
        status = opt_str(shipment.get("status"))
        diagnostics = self._messages(shipment.get("messages"), Operation.QUOTE, Severity.WARNING)
        if status == "ERROR":
            raise ProviderRejectedRequest(
                "Shippo could not create the shipment",
                provider=_PROVIDER,
                operation=Operation.QUOTE,
                code="shipment_error",
                issues=tuple(diagnostics),
            )
        if status != "SUCCESS":
            raise ProviderProtocolError(
                "unexpected shipment status for a synchronous request",
                provider=_PROVIDER,
                operation=Operation.QUOTE,
                code="unexpected_status",
            )
        shipment_id = as_str(shipment.get("object_id"), _PROVIDER, Operation.QUOTE, "object_id")
        fingerprint = request.fingerprint()
        quotes = []
        for raw in as_list(shipment.get("rates"), _PROVIDER, Operation.QUOTE, "rates"):
            try:
                quotes.append(self._rate(raw, shipment_id, fingerprint))
            except (ProviderProtocolError, ValueError):
                diagnostics.append(
                    Issue(
                        code="unparseable_rate",
                        message="a rate could not be interpreted and was skipped",
                        severity=Severity.WARNING,
                        source=IssueSource.ADAPTER,
                    )
                )
        if not quotes:
            outcome = QuoteOutcome.NO_SERVICE
        elif diagnostics:
            outcome = QuoteOutcome.PARTIAL
        else:
            outcome = QuoteOutcome.QUOTED
        return QuoteResult(outcome=outcome, quotes=tuple(quotes), diagnostics=tuple(diagnostics))

    def purchase_flow(
        self, request: ShipmentRequest, quote: RateQuote, *, idempotency_key: str
    ) -> Flow[PurchaseResult]:
        rate_id = quote.upstream_context.get("rate_id")
        if not rate_id:
            raise QuoteMismatch(
                "quote lacks Shippo purchase context",
                provider=_PROVIDER,
                operation=Operation.PURCHASE,
                code="missing_upstream_context",
            )
        # No documented idempotency mechanism: the key is not sent (see provider doc).
        try:
            resp = yield HttpRequest(
                "POST",
                "/transactions/",
                Operation.PURCHASE,
                json_body={"rate": rate_id, "async": False},
                mutating=True,
            )
        except OperationOutcomeUnknown as exc:
            # The transaction id is unknown at this point: reconciliation needs manual review
            # of the account's transactions (no verified lookup by rate is used).
            raise PurchaseOutcomeUnknown(
                "Shippo purchase outcome is unknown; review the account's transactions",
                provider=_PROVIDER,
                operation=Operation.PURCHASE,
                code=exc.code,
                request_id=exc.request_id,
                reconciliation_ref=None,
            ) from None
        return self._transaction(self._ok(resp, Operation.PURCHASE), Operation.PURCHASE, quote)

    def get_purchase_flow(self, ref: ProviderRef) -> Flow[PurchaseResult]:
        if ref.resource != "transaction":
            raise InvalidRequest(
                "Shippo purchase references must be transactions",
                provider=_PROVIDER,
                operation=Operation.GET_PURCHASE,
                code="unexpected_resource",
            )
        resp = yield HttpRequest(
            "GET",
            f"/transactions/{path_segment(ref.external_id)}",
            Operation.GET_PURCHASE,
            safe_read=True,
            mutating=False,
        )
        result = self._transaction(self._ok(resp, Operation.GET_PURCHASE), Operation.GET_PURCHASE)
        if result.ref != ref:
            raise ProviderProtocolError(
                "response refers to another transaction",
                provider=_PROVIDER,
                operation=Operation.GET_PURCHASE,
                code="unexpected_shape",
            )
        return result

    def refund_flow(self, ref: ProviderRef, *, idempotency_key: str) -> Flow[RefundResult]:
        if ref.resource != "transaction":
            raise InvalidRequest(
                "Shippo refunds apply to transactions",
                provider=_PROVIDER,
                operation=Operation.REFUND,
                code="unexpected_resource",
            )
        return self._refund(ref)

    def _refund(self, ref: ProviderRef) -> Flow[RefundResult]:
        try:
            resp = yield HttpRequest(
                "POST",
                "/refunds/",
                Operation.REFUND,
                json_body={"transaction": ref.external_id, "async": False},
                mutating=True,
            )
        except OperationOutcomeUnknown as exc:
            raise OperationOutcomeUnknown(
                "Shippo refund outcome is unknown; check the transaction status",
                provider=_PROVIDER,
                operation=Operation.REFUND,
                code=exc.code,
                request_id=exc.request_id,
                reconciliation_ref=ref,
            ) from None
        body = self._ok(resp, Operation.REFUND)
        raw = opt_str(body.get("status"))
        return RefundResult(
            ref=ref, status=_REFUND.get(raw or "", RefundStatus.UNKNOWN), provider_status=raw
        )
