"""Ship24 tracking adapter - read-only (sync and native async).

Only reads results of trackers that already exist in the configured Ship24 account (these reads
do not consume tracker quota per Ship24's documentation). Tracker creation and webhooks are not
implemented. Ship24 has no separate test environment, so DSNs must say ``?mode=live`` and the
host must pass ``allow_live=True``. See ``docs/providers/ship24.md``.
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from datetime import UTC, date, datetime
from typing import ClassVar

from pydantic import SecretStr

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
    InvalidRequest,
    ProviderAuthenticationError,
    ProviderError,
    ProviderPermissionError,
    ProviderProtocolError,
    ProviderRateLimited,
    ProviderRejectedRequest,
)
from anyshipping.models import Issue, TrackingEvent, TrackingRef, TrackingSnapshot
from anyshipping.tracking.base import HttpTrackingBackend, normalize_events
from anyshipping.transport import (
    Flow,
    HttpRequest,
    HttpResponse,
    parse_json,
    parse_retry_after,
    path_segment,
)

__all__ = ["MILESTONES", "Ship24Backend", "Ship24Settings", "parse_occurrence"]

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


class Ship24Settings(HttpSettings):
    api_key: SecretStr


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
            Operation.WEBHOOK_VERIFICATION: Knowledge.UNSUPPORTED,
        }
    )

    def auth_headers(self) -> Mapping[str, str]:
        assert isinstance(self.settings, Ship24Settings)  # noqa: S101 - enforced by registry
        return {"Authorization": f"Bearer {self.settings.api_key.get_secret_value()}"}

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

    def _event(self, raw: object, sequence: int) -> TrackingEvent:
        e = as_dict(raw, _PROVIDER, Operation.TRACK, "events[]")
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
        if milestone is not None and milestone not in MILESTONES:
            warnings.append(
                Issue(
                    code="unmapped_status",
                    message="provider status has no known mapping; reported as unknown",
                    severity=Severity.WARNING,
                    source=IssueSource.ADAPTER,
                )
            )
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
