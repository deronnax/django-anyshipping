"""Ship24 tracking adapter - read-only (sync and native async), plus inbound webhooks.

Only reads results of trackers that already exist in the configured Ship24 account (these reads
do not consume tracker quota per Ship24's documentation). Tracker creation is not implemented.
Webhook requests are authenticated against the configured webhook secret(s) before their body
is parsed. Ship24 has no separate test environment, so DSNs must say ``?mode=live`` and the
host must pass ``allow_live=True``. See ``docs/providers/ship24.md``.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from collections.abc import Mapping
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import ClassVar

from pydantic import Field, SecretStr, field_validator

from anyshipping._adapter import as_dict, as_list, opt_str, parse_iso_date
from anyshipping.capabilities import Capabilities
from anyshipping.config import BackendSettings, HttpSettings
from anyshipping.enums import (
    Environment,
    IssueSource,
    Knowledge,
    Operation,
    Severity,
    ShipmentStatus,
)
from anyshipping.errors import (
    ConfigurationError,
    InvalidRequest,
    ProviderAuthenticationError,
    ProviderError,
    ProviderPermissionError,
    ProviderProtocolError,
    ProviderRateLimited,
    ProviderRejectedRequest,
    WebhookAuthenticationError,
)
from anyshipping.models import (
    Issue,
    TrackingEvent,
    TrackingRef,
    TrackingSnapshot,
    TrackingUpdate,
)
from anyshipping.tracking.base import HttpTrackingBackend, normalize_events
from anyshipping.transport import (
    Flow,
    HttpRequest,
    HttpResponse,
    parse_json,
    parse_retry_after,
    path_segment,
)

__all__ = [
    "MILESTONES",
    "TRACKING_EVENTS_TOPIC",
    "Ship24Backend",
    "Ship24Settings",
    "parse_occurrence",
]

_PROVIDER = "ship24"

#: Ship24 ``statusMilestone`` -> normalized status (documented milestone list).
MILESTONES: Mapping[str, ShipmentStatus] = {
    "pending": ShipmentStatus.UNKNOWN,
    "info_received": ShipmentStatus.PRE_TRANSIT,
    "in_transit": ShipmentStatus.IN_TRANSIT,
    "out_for_delivery": ShipmentStatus.OUT_FOR_DELIVERY,
    "failed_attempt": ShipmentStatus.DELIVERY_FAILED,
    "available_for_pickup": ShipmentStatus.READY_FOR_PICKUP,
    "delivered": ShipmentStatus.DELIVERED,
    "exception": ShipmentStatus.EXCEPTION,
}
#: Refinements by documented ``statusCode`` examples.
_STATUS_CODES: Mapping[str, ShipmentStatus] = {
    "exception_return": ShipmentStatus.RETURN_TO_SENDER,
}
#: Webhook topic of tracking results (the only topic parsed into events).
TRACKING_EVENTS_TOPIC = "tracking/events"
_MAX_WEBHOOK_SECRETS = 2  # current + new, during Ship24's 7-day rotation window


def parse_occurrence(value: object) -> tuple[datetime | None, datetime | date | None]:
    """Parse Ship24 ``occurrenceDatetime`` without inventing an offset.

    Returns ``(aware_utc, None)`` when an offset/``Z`` is present, ``(None, local)`` for a
    carrier-local datetime or a date-only value, ``(None, None)`` when absent or unparsable.
    """
    if not isinstance(value, str) or not value:
        return None, None
    if len(value) == 10:
        d = parse_iso_date(value)
        return None, d
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None, None
    if dt.tzinfo is None or dt.utcoffset() is None:
        return None, dt
    return dt.astimezone(UTC), None


def _status(milestone: str | None, code: str | None) -> ShipmentStatus:
    if code is not None and code in _STATUS_CODES:
        return _STATUS_CODES[code]
    return MILESTONES.get(milestone or "", ShipmentStatus.UNKNOWN)


def _unmapped(milestone: str | None) -> Issue | None:
    if milestone is None or milestone in MILESTONES:
        return None
    return Issue(
        code="unmapped_status",
        message="provider status has no known mapping; reported as unknown",
        severity=Severity.WARNING,
        source=IssueSource.ADAPTER,
    )


def _digest(value: str) -> bytes:
    # Comparing fixed-length digests keeps the comparison constant-time regardless of length.
    return hashlib.sha256(value.encode("utf-8", "surrogatepass")).digest()


class Ship24Settings(HttpSettings):
    api_key: SecretStr
    webhook_secrets: tuple[SecretStr, ...] = Field(default=(), max_length=_MAX_WEBHOOK_SECRETS)
    """Accepted webhook secrets: the current one, plus the new one during a rotation."""
    max_webhook_bytes: int = Field(default=5_000_000, gt=0, le=50_000_000)

    @field_validator("webhook_secrets", mode="before")
    @classmethod
    def _one_secret(cls, value: object) -> object:
        return (value,) if isinstance(value, str | SecretStr) else value

    @field_validator("webhook_secrets")
    @classmethod
    def _valid_secrets(cls, value: tuple[SecretStr, ...]) -> tuple[SecretStr, ...]:
        raw = [v.get_secret_value() for v in value]
        if any(not r or r != r.strip() for r in raw):
            raise ValueError("webhook secrets must be non-empty without surrounding spaces")
        if len(set(raw)) != len(raw):
            raise ValueError("webhook secrets must be distinct")
        return value


class Ship24Backend(HttpTrackingBackend):
    name: ClassVar[str] = _PROVIDER
    base_url: ClassVar[str] = "https://api.ship24.com/public/v1"
    Settings: ClassVar[type[BackendSettings]] = Ship24Settings
    supported_environments: ClassVar[frozenset[Environment]] = frozenset({Environment.LIVE})
    capabilities: ClassVar[Capabilities] = Capabilities(
        {
            Operation.TRACK: Knowledge.SUPPORTED,
            Operation.TRACK_BY_NUMBER: Knowledge.SUPPORTED,
            Operation.REGISTER_TRACKER: Knowledge.UNSUPPORTED,
            Operation.WEBHOOK_VERIFICATION: Knowledge.SUPPORTED,
        }
    )

    @property
    def _settings(self) -> Ship24Settings:
        assert isinstance(self.settings, Ship24Settings)  # noqa: S101 - enforced by registry
        return self.settings

    def auth_headers(self) -> Mapping[str, str]:
        return {"Authorization": f"Bearer {self._settings.api_key.get_secret_value()}"}

    def _error(self, resp: HttpResponse) -> ProviderError:
        op = Operation.TRACK
        issues: list[Issue] = []
        code: str | None = None
        try:
            body = parse_json(resp, provider=_PROVIDER, operation=op)
        except ProviderProtocolError:
            body = None  # e.g. 429 has a plain-text body
        if isinstance(body, Mapping):
            for err in as_list(body.get("errors"), _PROVIDER, op, "errors"):
                if isinstance(err, Mapping):
                    code = code or opt_str(err.get("code"))
                    issues.append(
                        Issue(
                            code=opt_str(err.get("code")) or "error",
                            message=opt_str(err.get("message")) or "",
                            source=IssueSource.PROVIDER,
                        )
                    )
        cls: type[ProviderError]
        if (
            resp.status in (400,) and code in ("auth_missing_header", "auth_invalid_header")
        ) or resp.status == 401:
            cls = ProviderAuthenticationError
        elif resp.status in (403, 422):
            cls = ProviderPermissionError
        elif resp.status == 429:
            cls = ProviderRateLimited
        else:
            cls = ProviderRejectedRequest
        retry_after = (
            parse_retry_after(resp.header("retry-after"), now=time.time())
            if resp.status == 429
            else None
        )
        return cls(
            "tracking request failed",
            provider=_PROVIDER,
            operation=op,
            code=code or f"http_{resp.status}",
            retry_after=retry_after,
            issues=tuple(issues),
        )

    def _event(
        self, raw: object, sequence: int | None, op: Operation = Operation.TRACK
    ) -> TrackingEvent:
        e = as_dict(raw, _PROVIDER, op, "events[]")
        milestone = opt_str(e.get("statusMilestone"))
        code = opt_str(e.get("statusCode"))
        aware, local = parse_occurrence(e.get("occurrenceDatetime"))
        return TrackingEvent(
            status=_status(milestone, code),
            provider_status_code=code or milestone,
            description=opt_str(e.get("status")),
            location=opt_str(e.get("location")),
            occurred_at=aware,
            occurred_local=local,
            event_id=opt_str(e.get("eventId")),
            sequence=sequence,
        )

    def status_flow(self, ref: TrackingRef) -> Flow[TrackingSnapshot]:
        if ref.tracker_id is not None:
            path = f"/trackers/{path_segment(ref.tracker_id)}/results"
        else:
            assert ref.tracking_number is not None  # noqa: S101 - TrackingRef invariant
            path = f"/trackers/search/{path_segment(ref.tracking_number)}/results"
        resp = yield HttpRequest("GET", path, Operation.TRACK, safe_read=True, mutating=False)
        if not 200 <= resp.status < 300:
            raise self._error(resp)
        body = as_dict(
            parse_json(resp, provider=_PROVIDER, operation=Operation.TRACK),
            _PROVIDER,
            Operation.TRACK,
            "body",
        )
        data = as_dict(body.get("data"), _PROVIDER, Operation.TRACK, "data")
        trackings = as_list(data.get("trackings"), _PROVIDER, Operation.TRACK, "data.trackings")
        now = self.clock()
        if not trackings:
            return TrackingSnapshot(
                ref=ref,
                status=ShipmentStatus.UNKNOWN,
                retrieved_at=now,
                warnings=(
                    Issue(
                        code="no_tracker",
                        message="no existing tracker matches this reference in the account",
                        severity=Severity.INFO,
                        source=IssueSource.PROVIDER,
                    ),
                ),
            )
        if len(trackings) > 1:
            raise InvalidRequest(
                "several trackers match this tracking number; use the tracker id",
                provider=_PROVIDER,
                operation=Operation.TRACK,
                code="ambiguous_tracking_reference",
            )
        tracking = as_dict(trackings[0], _PROVIDER, Operation.TRACK, "tracking")
        shipment = tracking.get("shipment")
        shipment = shipment if isinstance(shipment, Mapping) else {}
        raw_events = as_list(tracking.get("events"), _PROVIDER, Operation.TRACK, "events")
        # Ship24 returns events most recent first: reverse to oldest first and number them.
        events = [self._event(raw, seq) for seq, raw in enumerate(reversed(raw_events))]
        milestone = opt_str(shipment.get("statusMilestone"))
        code = opt_str(shipment.get("statusCode"))
        status = _status(milestone, code)
        warnings: list[Issue] = []
        if (unmapped := _unmapped(milestone)) is not None:
            warnings.append(unmapped)
        if not raw_events:
            warnings.append(
                Issue(
                    code="no_events",
                    message="tracker exists but has no events yet",
                    severity=Severity.INFO,
                    source=IssueSource.PROVIDER,
                )
            )
        delivery = shipment.get("delivery")
        estimated = (
            parse_iso_date(delivery.get("estimatedDeliveryDate"))
            if isinstance(delivery, Mapping)
            else None
        )
        tracker = tracking.get("tracker")
        tracker_id = opt_str(tracker.get("trackerId")) if isinstance(tracker, Mapping) else None
        resolved_ref = ref
        if ref.tracker_id is None and tracker_id is not None:
            resolved_ref = ref.model_copy(update={"tracker_id": tracker_id})
        return TrackingSnapshot(
            ref=resolved_ref,
            status=status,
            provider_status_code=code or milestone,
            events=normalize_events(events),
            estimated_delivery=estimated,
            retrieved_at=now,
            warnings=tuple(warnings),
        )

    # -- webhooks ------------------------------------------------------------------------------

    def verify_webhook(self, headers: Mapping[str, str]) -> None:
        """Check ``Authorization: Bearer <webhook secret>`` against every configured secret.

        All secrets are compared in constant time, without short-circuiting, and the error
        never says which check failed.
        """
        secrets = self._settings.webhook_secrets
        if not secrets:
            raise ConfigurationError(
                "no webhook secret configured (OPTIONS 'webhook_secrets')",
                provider=_PROVIDER,
                operation=Operation.WEBHOOK_VERIFICATION,
                code="webhook_secret_missing",
            )
        values = [v for k, v in headers.items() if k.lower() == "authorization"]
        scheme, _, token = (values[0] if len(values) == 1 else "").partition(" ")
        given = _digest(token)
        matched = False
        for secret in secrets:
            matched |= hmac.compare_digest(given, _digest(secret.get_secret_value()))
        if not (matched and scheme.lower() == "bearer"):
            raise WebhookAuthenticationError(
                "webhook request is not authenticated",
                provider=_PROVIDER,
                operation=Operation.WEBHOOK_VERIFICATION,
            )

    def parse_webhook(self, body: bytes) -> tuple[TrackingUpdate, ...]:
        """Parse a verified Ship24 webhook body into one update per ``trackings[]`` item.

        ``tracking/events`` messages carry only the new event(s), not the full history. Other
        topics (e.g. proof of delivery) are returned without events and with an
        ``unsupported_topic`` warning, so the host can acknowledge them without acting on them.
        """
        op = Operation.WEBHOOK_VERIFICATION
        if len(body) > self._settings.max_webhook_bytes:
            raise ProviderProtocolError(
                "webhook body exceeds the configured size limit",
                provider=_PROVIDER,
                operation=op,
                code="webhook_too_large",
            )
        try:
            payload: object = json.loads(body, parse_float=Decimal)
        except (ValueError, UnicodeDecodeError):
            raise ProviderProtocolError(
                "webhook body is not valid JSON", provider=_PROVIDER, operation=op, code="bad_json"
            ) from None
        top = as_dict(payload, _PROVIDER, op, "body")
        items = as_list(top.get("trackings"), _PROVIDER, op, "trackings")
        if not items:
            raise ProviderProtocolError(
                "webhook carries no tracking", provider=_PROVIDER, operation=op, code="no_trackings"
            )
        return tuple(self._update(item, op) for item in items)

    def _update(self, raw: object, op: Operation) -> TrackingUpdate:
        item = as_dict(raw, _PROVIDER, op, "trackings[]")
        metadata = item.get("metadata")
        metadata = metadata if isinstance(metadata, Mapping) else {}
        tracker = as_dict(item.get("tracker"), _PROVIDER, op, "tracker")
        tracker_id = opt_str(tracker.get("trackerId"))
        tracking_number = opt_str(tracker.get("trackingNumber"))
        if tracker_id is None and tracking_number is None:
            raise ProviderProtocolError(
                "webhook tracker has no identifier",
                provider=_PROVIDER,
                operation=op,
                code="missing_tracker_id",
            )
        ref = TrackingRef(
            provider=self.identity.provider,
            account=self.identity.account,
            environment=self.identity.environment,
            tracker_id=tracker_id,
            tracking_number=tracking_number,
        )
        topic = opt_str(metadata.get("topic")) or ""
        generated_at, _ = parse_occurrence(metadata.get("generatedAt"))
        status: ShipmentStatus | None = None
        code: str | None = None
        events: tuple[TrackingEvent, ...] = ()
        warnings: list[Issue] = []
        if topic == TRACKING_EVENTS_TOPIC:
            # Delivery order is not guaranteed: keep the message order, invent no sequence.
            raw_events = as_list(item.get("events"), _PROVIDER, op, "events")
            events = normalize_events(self._event(e, None, op) for e in raw_events)
            shipment = item.get("shipment")
            shipment = shipment if isinstance(shipment, Mapping) else {}
            milestone = opt_str(shipment.get("statusMilestone"))
            status_code = opt_str(shipment.get("statusCode"))
            if milestone or status_code:
                status = _status(milestone, status_code)
            code = status_code or milestone
            if (unmapped := _unmapped(milestone)) is not None:
                warnings.append(unmapped)
        else:
            warnings.append(
                Issue(
                    code="unsupported_topic",
                    message="webhook topic is not parsed by this adapter",
                    severity=Severity.INFO,
                    source=IssueSource.ADAPTER,
                )
            )
        return TrackingUpdate(
            ref=ref,
            topic=topic,
            message_id=opt_str(metadata.get("messageId")),
            generated_at=generated_at,
            status=status,
            provider_status_code=code,
            events=events,
            received_at=self.clock(),
            warnings=tuple(warnings),
        )
