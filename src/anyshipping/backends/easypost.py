"""EasyPost adapter (raw HTTPX, sans-I/O flows; sync and native async).

API: ``https://api.easypost.com/v2`` (see ``docs/providers/easypost.md`` for sources, mapping,
assumptions and what was verified). Offline-tested against synthetic, documented-shape fixtures
only; never exercised against a live account by this project.
"""

from __future__ import annotations

import base64
import time
from collections.abc import Mapping
from typing import ClassVar

from pydantic import SecretStr

from anyshipping._adapter import (
    as_bool,
    as_decimal,
    as_dict,
    as_int,
    as_list,
    as_str,
    grams_to_ounces,
    mm_to_inches,
    opt_str,
    parse_iso_date,
    unsupported_field,
)
from anyshipping.backends.base import HttpShippingBackend
from anyshipping.capabilities import Capabilities
from anyshipping.config import BackendSettings, HttpSettings
from anyshipping.enums import (
    CustomsContents,
    DocumentType,
    Environment,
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

__all__ = ["EasyPostBackend", "EasyPostSettings"]

_PROVIDER = "easypost"
_MODE = {Environment.TEST: "test", Environment.LIVE: "production"}
_CONTENTS = {
    CustomsContents.MERCHANDISE: "merchandise",
    CustomsContents.GIFT: "gift",
    CustomsContents.DOCUMENTS: "documents",
    CustomsContents.SAMPLE: "sample",
    CustomsContents.RETURNED_GOODS: "returned_goods",
    CustomsContents.HUMANITARIAN_DONATION: "humanitarian_donation",
    CustomsContents.OTHER: "other",
}
_REFUND = {
    "submitted": RefundStatus.PENDING,
    "refunded": RefundStatus.APPROVED,
    "rejected": RefundStatus.REJECTED,
}
_LABEL_URLS = (
    ("label_url", None),
    ("label_pdf_url", "application/pdf"),
    ("label_zpl_url", "application/x-zpl"),
    ("label_epl2_url", "application/x-epl2"),
)


class EasyPostSettings(HttpSettings):
    api_key: SecretStr
    """Test or production API key; must match the DSN mode (checked on every response)."""


class EasyPostBackend(HttpShippingBackend):
    name: ClassVar[str] = _PROVIDER
    base_url: ClassVar[str] = "https://api.easypost.com/v2"
    request_id_header: ClassVar[str | None] = "x-ep-request-uuid"
    Settings: ClassVar[type[BackendSettings]] = EasyPostSettings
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

    def auth_headers(self) -> Mapping[str, str]:
        assert isinstance(self.settings, EasyPostSettings)  # noqa: S101 - enforced by registry
        token = base64.b64encode(f"{self.settings.api_key.get_secret_value()}:".encode()).decode()
        return {"Authorization": f"Basic {token}"}

    # ------------------------------------------------------------------------------------------
    # Request mapping (domain -> EasyPost)
    # ------------------------------------------------------------------------------------------

    def _address(self, party: Party, path: str) -> dict[str, object]:
        a = party.address
        if len(a.lines) > 2:
            raise unsupported_field(_PROVIDER, f"{path}.address.lines[2]", Operation.QUOTE)
        if a.dependent_locality is not None:
            raise unsupported_field(
                _PROVIDER, f"{path}.address.dependent_locality", Operation.QUOTE
            )
        out: dict[str, object] = {
            "name": party.name,
            "street1": a.lines[0],
            "country": a.country_code,
        }
        optional = {
            "street2": a.lines[1] if len(a.lines) > 1 else None,
            "company": party.organization,
            "city": a.city,
            "state": a.administrative_area,
            "zip": a.postal_code,
            "phone": party.phone,
            "email": party.email,
            "residential": a.residential,
        }
        out.update({k: v for k, v in optional.items() if v is not None})
        return out

    def _customs(self, customs: CustomsDeclaration) -> dict[str, object]:
        if customs.incoterm is not None:
            raise unsupported_field(_PROVIDER, "customs.incoterm", Operation.QUOTE)
        if customs.invoice_number is not None:
            raise unsupported_field(_PROVIDER, "customs.invoice_number", Operation.QUOTE)
        items = []
        for item in customs.items:
            # EasyPost customs item "value" and "weight" are line totals (confirmed on a test-mode
            # commercial invoice, see provider doc).
            line: dict[str, object] = {
                "description": item.description,
                "quantity": item.quantity,
                "value": str(item.unit_value.amount * item.quantity),
                "currency": item.unit_value.currency,
            }
            if item.unit_mass_g is not None:
                line["weight"] = str(grams_to_ounces(item.unit_mass_g * item.quantity))
            if item.hs_code is not None:
                line["hs_tariff_number"] = item.hs_code
            if item.origin_country is not None:
                line["origin_country"] = item.origin_country
            if item.sku is not None:
                line["code"] = item.sku
            items.append(line)
        info: dict[str, object] = {
            "contents_type": _CONTENTS[customs.contents],
            "customs_certify": customs.certify,
            "customs_items": items,
        }
        optional = {
            "contents_explanation": customs.contents_explanation,
            "customs_signer": customs.signer,
            "non_delivery_option": customs.non_delivery.value if customs.non_delivery else None,
            "restriction_type": customs.restriction.value if customs.restriction else None,
            "restriction_comments": customs.restriction_comments,
            "eel_pfc": customs.export_filing_reference,
        }
        info.update({k: v for k, v in optional.items() if v is not None})
        return info

    def shipment_body(self, request: ShipmentRequest) -> dict[str, object]:
        """EasyPost ``POST /shipments`` body. Never sends ``verify*`` keys (see provider doc)."""
        if len(request.parcels) != 1:
            raise InvalidRequest(
                "this adapter supports exactly one parcel per shipment",
                provider=_PROVIDER,
                operation=Operation.QUOTE,
                code="multi_parcel_unsupported",
            )
        parcel = request.parcels[0]
        parcel_body: dict[str, object] = {"weight": str(grams_to_ounces(parcel.mass_g))}
        if parcel.dimensions is not None:
            d = parcel.dimensions
            parcel_body.update(
                length=str(mm_to_inches(d.length_mm)),
                width=str(mm_to_inches(d.width_mm)),
                height=str(mm_to_inches(d.height_mm)),
            )
        shipment: dict[str, object] = {
            "from_address": self._address(request.sender, "sender"),
            "to_address": self._address(request.recipient, "recipient"),
            "parcel": parcel_body,
        }
        if isinstance(request.customs, CustomsDeclaration):
            shipment["customs_info"] = self._customs(request.customs)
        elif request.customs is None and request.is_cross_border:
            raise InvalidRequest(
                "EasyPost requires customs information to rate international shipments",
                provider=_PROVIDER,
                operation=Operation.QUOTE,
                code="customs_declaration_required",
                issues=(
                    Issue(
                        code="customs_declaration_required",
                        message="provide a CustomsDeclaration or an explicit CustomsNotApplicable",
                        field_path="customs",
                        source=IssueSource.ADAPTER,
                    ),
                ),
            )
        if request.customer_reference is not None:
            shipment["reference"] = request.customer_reference
        return {"shipment": shipment}

    # ------------------------------------------------------------------------------------------
    # Response mapping (EasyPost -> domain)
    # ------------------------------------------------------------------------------------------

    def _error(self, resp: HttpResponse, operation: Operation) -> ProviderError:
        code = None
        issues: list[Issue] = []
        try:
            body = parse_json(resp, provider=_PROVIDER, operation=operation)
        except ProviderProtocolError:
            body = None
        error = body.get("error") if isinstance(body, Mapping) else None
        if isinstance(error, Mapping):
            code = opt_str(error.get("code"))
            message = opt_str(error.get("message")) or ""
            issues.append(Issue(code=code or "error", message=message, source=IssueSource.PROVIDER))
            for entry in as_list(error.get("errors"), _PROVIDER, operation, "error.errors"):
                if isinstance(entry, Mapping):
                    issues.append(
                        Issue(
                            code=opt_str(entry.get("code")) or code or "field_error",
                            message=opt_str(entry.get("message")) or "",
                            field_path=opt_str(entry.get("field")),
                            source=IssueSource.PROVIDER,
                        )
                    )
                elif isinstance(entry, str):
                    issues.append(
                        Issue(code=code or "error", message=entry, source=IssueSource.PROVIDER)
                    )
        cls: type[ProviderError]
        # An unknown or deactivated key is answered with 403 APIKEY.INACTIVE (observed in test
        # mode), so the error code, not only the status, identifies credential failures.
        if resp.status == 401 or (resp.status == 403 and (code or "").startswith("APIKEY.")):
            cls, message = ProviderAuthenticationError, "authentication failed"
        elif resp.status in (402, 403):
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
            code=code,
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
        if "error" in body:  # application-level failure inside a success envelope
            raise self._error(
                HttpResponse(
                    status=422,
                    headers=resp.headers,
                    content=resp.content,
                    request_id=resp.request_id,
                ),
                operation,
            )
        mode = body.get("mode")
        if mode != _MODE[self.identity.environment]:
            raise ProviderProtocolError(
                "response environment does not match the configured mode (wrong API key?)",
                provider=_PROVIDER,
                operation=operation,
                code="environment_mismatch",
                request_id=resp.request_id,
            )
        return body

    def _ref(self, shipment_id: str) -> ProviderRef:
        i = self.identity
        return ProviderRef(
            provider=_PROVIDER,
            account=i.account,
            environment=i.environment,
            resource="shipment",
            external_id=shipment_id,
        )

    def _rate(
        self, raw: object, request: ShipmentRequest, shipment_id: str, fingerprint: str
    ) -> RateQuote:
        op = Operation.QUOTE
        rate = as_dict(raw, _PROVIDER, op, "rate")
        rate_id = as_str(rate.get("id"), _PROVIDER, op, "rate.id")
        amount = as_decimal(rate.get("rate"), _PROVIDER, op, "rate.rate")
        currency = as_str(rate.get("currency"), _PROVIDER, op, "rate.currency")
        days = as_int(rate.get("delivery_days"))
        estimate = DeliveryEstimate(
            min_days=days,
            max_days=days,
            estimated_date=parse_iso_date(rate.get("delivery_date")),
            guaranteed=as_bool(rate.get("delivery_date_guaranteed")),
        )
        i = self.identity
        return RateQuote(
            quote_id=rate_id,
            provider=_PROVIDER,
            account=i.account,
            environment=i.environment,
            request_fingerprint=fingerprint,
            upstream_context={"shipment_id": shipment_id, "rate_id": rate_id},
            carrier=opt_str(rate.get("carrier")),
            service=opt_str(rate.get("service")),
            service_code=opt_str(rate.get("service")),
            total=Money(amount=amount, currency=currency),
            estimated_delivery=estimate,
            quoted_at=self.clock(),
            expires_at=None,
        )

    def _purchase_result(
        self, shipment: Mapping[str, object], ref: ProviderRef, expected_rate_id: str | None = None
    ) -> PurchaseResult:
        op = Operation.GET_PURCHASE if expected_rate_id is None else Operation.PURCHASE
        if shipment.get("id") != ref.external_id:
            raise ProviderProtocolError(
                "response refers to another shipment",
                provider=_PROVIDER,
                operation=op,
                code="unexpected_shape",
            )
        selected = shipment.get("selected_rate")
        selected = (
            as_dict(selected, _PROVIDER, op, "selected_rate") if selected is not None else None
        )
        label = shipment.get("postage_label")
        label = as_dict(label, _PROVIDER, op, "postage_label") if label is not None else None
        warnings: list[Issue] = []
        documents: list[ShippingDocument] = []
        if label is not None:
            file_type = opt_str(label.get("label_file_type"))
            for key, media in _LABEL_URLS:
                url = opt_str(label.get(key))
                if url:
                    documents.append(
                        ShippingDocument(
                            type=DocumentType.LABEL,
                            media_type=media or file_type or "application/octet-stream",
                            locator=DocumentLocator(url=url),
                            parcel_index=0,
                        )
                    )
        for raw_form in as_list(shipment.get("forms"), _PROVIDER, op, "forms"):
            form = as_dict(raw_form, _PROVIDER, op, "forms[]")
            url = opt_str(form.get("form_url"))
            if url:
                form_type = opt_str(form.get("form_type"))
                documents.append(
                    ShippingDocument(
                        type=DocumentType.INVOICE
                        if form_type == "commercial_invoice"
                        else DocumentType.OTHER,
                        media_type="application/pdf",
                        locator=DocumentLocator(url=url),
                        description=form_type,
                    )
                )
        has_label = any(d.type is DocumentType.LABEL for d in documents)
        status = PurchaseStatus.PURCHASED if has_label else PurchaseStatus.UNKNOWN_OUTCOME
        if not has_label:
            warnings.append(
                Issue(
                    code="no_label_present",
                    message="no postage label on the shipment; reconcile or review manually",
                    severity=Severity.WARNING,
                    source=IssueSource.ADAPTER,
                )
            )
        selected_id = opt_str(selected.get("id")) if selected else None
        if expected_rate_id is not None and has_label and selected_id != expected_rate_id:
            status = PurchaseStatus.UNKNOWN_OUTCOME
            warnings.append(
                Issue(
                    code="selected_rate_mismatch",
                    message="the purchased rate differs from the selected quote; review manually",
                    severity=Severity.ERROR,
                    source=IssueSource.ADAPTER,
                )
            )
        refund_status = opt_str(shipment.get("refund_status"))
        if refund_status:
            warnings.append(
                Issue(
                    code=f"refund_status_{refund_status}",
                    message="postage refund status reported by provider",
                    severity=Severity.INFO,
                    source=IssueSource.PROVIDER,
                )
            )
        tracking: list[TrackingRef] = []
        tracking_code = opt_str(shipment.get("tracking_code"))
        if tracking_code:
            tracker = shipment.get("tracker")
            tracker_id = opt_str(tracker.get("id")) if isinstance(tracker, Mapping) else None
            i = self.identity
            tracking.append(
                TrackingRef(
                    provider=_PROVIDER,
                    account=i.account,
                    environment=i.environment,
                    tracker_id=tracker_id,
                    tracking_number=tracking_code,
                    carrier=opt_str(selected.get("carrier")) if selected else None,
                )
            )
        return PurchaseResult(
            ref=ref,
            status=status,
            quote_id=selected_id,
            carrier=opt_str(selected.get("carrier")) if selected else None,
            service=opt_str(selected.get("service")) if selected else None,
            charged=None,
            tracking=tuple(tracking),
            documents=tuple(documents),
            warnings=tuple(warnings),
            reconciliation_ref=None if status is PurchaseStatus.PURCHASED else ref,
        )

    # ------------------------------------------------------------------------------------------
    # Flows
    # ------------------------------------------------------------------------------------------

    def quote_flow(self, request: ShipmentRequest) -> Flow[QuoteResult]:
        body = self.shipment_body(request)
        # Creates a (non-purchased) EasyPost Shipment object: not side-effect free, never retried.
        resp = yield HttpRequest(
            "POST", "/shipments", Operation.QUOTE, json_body=body, mutating=False
        )
        shipment = self._ok(resp, Operation.QUOTE)
        shipment_id = as_str(shipment.get("id"), _PROVIDER, Operation.QUOTE, "id")
        fingerprint = request.fingerprint()
        quotes: list[RateQuote] = []
        diagnostics: list[Issue] = []
        for raw in as_list(shipment.get("rates"), _PROVIDER, Operation.QUOTE, "rates"):
            try:
                quotes.append(self._rate(raw, request, shipment_id, fingerprint))
            except (ProviderProtocolError, ValueError):
                diagnostics.append(
                    Issue(
                        code="unparseable_rate",
                        message="a rate could not be interpreted and was skipped",
                        severity=Severity.WARNING,
                        source=IssueSource.ADAPTER,
                    )
                )
        for raw in as_list(shipment.get("messages"), _PROVIDER, Operation.QUOTE, "messages"):
            if isinstance(raw, Mapping):
                carrier = opt_str(raw.get("carrier")) or "carrier"
                diagnostics.append(
                    Issue(
                        code=opt_str(raw.get("type")) or "rate_message",
                        message=f"{carrier}: {opt_str(raw.get('message')) or ''}",
                        severity=Severity.WARNING,
                        source=IssueSource.PROVIDER,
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
        shipment_id = quote.upstream_context.get("shipment_id")
        rate_id = quote.upstream_context.get("rate_id")
        if not shipment_id or not rate_id:
            raise QuoteMismatch(
                "quote lacks EasyPost purchase context",
                provider=_PROVIDER,
                operation=Operation.PURCHASE,
                code="missing_upstream_context",
            )
        ref = self._ref(shipment_id)
        # EasyPost documents no idempotency mechanism: the key is NOT sent (see provider doc).
        try:
            resp = yield HttpRequest(
                "POST",
                f"/shipments/{path_segment(shipment_id)}/buy",
                Operation.PURCHASE,
                json_body={"rate": {"id": rate_id}},
                mutating=True,
            )
        except OperationOutcomeUnknown as exc:
            raise PurchaseOutcomeUnknown(
                "EasyPost purchase outcome is unknown; reconcile with get_purchase",
                provider=_PROVIDER,
                operation=Operation.PURCHASE,
                code=exc.code,
                request_id=exc.request_id,
                reconciliation_ref=ref,
            ) from None
        shipment = self._ok(resp, Operation.PURCHASE)
        return self._purchase_result(shipment, ref, expected_rate_id=rate_id)

    def get_purchase_flow(self, ref: ProviderRef) -> Flow[PurchaseResult]:
        if ref.resource != "shipment":
            raise InvalidRequest(
                "EasyPost references must be shipments",
                provider=_PROVIDER,
                operation=Operation.GET_PURCHASE,
                code="unexpected_resource",
            )
        resp = yield HttpRequest(
            "GET",
            f"/shipments/{path_segment(ref.external_id)}",
            Operation.GET_PURCHASE,
            safe_read=True,
            mutating=False,
        )
        return self._purchase_result(self._ok(resp, Operation.GET_PURCHASE), ref)

    def refund_flow(self, ref: ProviderRef, *, idempotency_key: str) -> Flow[RefundResult]:
        if ref.resource != "shipment":
            raise InvalidRequest(
                "EasyPost references must be shipments",
                provider=_PROVIDER,
                operation=Operation.REFUND,
                code="unexpected_resource",
            )
        return self._refund(ref)

    def _refund(self, ref: ProviderRef) -> Flow[RefundResult]:
        try:
            resp = yield HttpRequest(
                "POST",
                f"/shipments/{path_segment(ref.external_id)}/refund",
                Operation.REFUND,
                mutating=True,
            )
        except OperationOutcomeUnknown as exc:
            raise OperationOutcomeUnknown(
                "EasyPost refund outcome is unknown; check refund_status with get_purchase",
                provider=_PROVIDER,
                operation=Operation.REFUND,
                code=exc.code,
                request_id=exc.request_id,
                reconciliation_ref=ref,
            ) from None
        shipment = self._ok(resp, Operation.REFUND)
        raw = opt_str(shipment.get("refund_status"))
        return RefundResult(
            ref=ref,
            status=_REFUND.get(raw or "", RefundStatus.UNKNOWN),
            provider_status=raw,
        )
