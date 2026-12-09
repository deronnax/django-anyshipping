"""Deterministic in-memory tracking backend (no network, synthetic events only)."""

from __future__ import annotations

import asyncio
from collections import Counter
from datetime import UTC, date, datetime
from enum import StrEnum
from typing import ClassVar

from anyshipping.capabilities import AsyncSupport, Capabilities
from anyshipping.config import BackendSettings
from anyshipping.enums import IssueSource, Knowledge, Operation, Severity, ShipmentStatus
from anyshipping.errors import ConfigurationError, ProviderRejectedRequest
from anyshipping.models import Issue, TrackingEvent, TrackingRef, TrackingSnapshot
from anyshipping.tracking.base import TrackingBackend, normalize_events

__all__ = ["FakeTrackingBackend", "FakeTrackingScenario", "FakeTrackingSettings"]


class FakeTrackingScenario(StrEnum):
    IN_TRANSIT = "in_transit"
    """Events delivered out of order and with a duplicate."""
    DELIVERED = "delivered"
    UNKNOWN_CODE = "unknown_code"
    """Latest event carries a provider code with no known mapping."""
    EMPTY = "empty"
    NOT_FOUND = "not_found"


class FakeTrackingSettings(BackendSettings):
    scenario: FakeTrackingScenario = FakeTrackingScenario.IN_TRANSIT


def _event(
    seq: int, status: ShipmentStatus, code: str, desc: str, when: datetime | date
) -> TrackingEvent:
    if isinstance(when, datetime):
        return TrackingEvent(
            status=status,
            provider_status_code=code,
            description=desc,
            occurred_at=when,
            event_id=f"fakeevt_{seq}",
            sequence=seq,
        )
    return TrackingEvent(
        status=status,
        provider_status_code=code,
        description=desc,
        occurred_local=when,
        event_id=f"fakeevt_{seq}",
        sequence=seq,
    )


_BASE_EVENTS = (
    _event(
        1,
        ShipmentStatus.PRE_TRANSIT,
        "info_received",
        "Label created",
        datetime(2026, 1, 5, 9, 0, tzinfo=UTC),
    ),
    _event(
        2,
        ShipmentStatus.PICKED_UP,
        "picked_up",
        "Picked up",
        datetime(2026, 1, 5, 17, 30, tzinfo=UTC),
    ),
    _event(3, ShipmentStatus.IN_TRANSIT, "in_transit", "Departed facility", date(2026, 1, 6)),
)


class FakeTrackingBackend(TrackingBackend):
    name: ClassVar[str] = "fake"
    async_support: ClassVar[AsyncSupport] = AsyncSupport.NATIVE
    Settings: ClassVar[type[BackendSettings]] = FakeTrackingSettings
    capabilities: ClassVar[Capabilities] = Capabilities(
        {
            Operation.TRACK: Knowledge.SUPPORTED,
            Operation.TRACK_BY_NUMBER: Knowledge.SUPPORTED,
            Operation.REGISTER_TRACKER: Knowledge.UNSUPPORTED,
            Operation.WEBHOOK_VERIFICATION: Knowledge.UNSUPPORTED,
        }
    )

    def setup(self) -> None:
        self.calls: Counter[Operation] = Counter()

    def get_status(self, ref: TrackingRef) -> TrackingSnapshot:
        self.calls[Operation.TRACK] += 1
        if not isinstance(self.settings, FakeTrackingSettings):  # pragma: no cover
            raise ConfigurationError("unexpected settings type", code="settings_type")
        scenario = self.settings.scenario
        if scenario is FakeTrackingScenario.NOT_FOUND:
            raise ProviderRejectedRequest(
                "unknown tracking reference",
                provider=self.name,
                operation=Operation.TRACK,
                code="not_found",
            )
        warnings: tuple[Issue, ...] = ()
        if scenario is FakeTrackingScenario.EMPTY:
            raw: list[TrackingEvent] = []
            status = ShipmentStatus.UNKNOWN
            code = None
            warnings = (
                Issue(
                    code="no_events",
                    message="no tracking events yet",
                    severity=Severity.INFO,
                    source=IssueSource.PROVIDER,
                ),
            )
        else:
            # Out of order and duplicated on purpose.
            raw = [_BASE_EVENTS[2], _BASE_EVENTS[0], _BASE_EVENTS[1], _BASE_EVENTS[0]]
            status, code = ShipmentStatus.IN_TRANSIT, "in_transit"
            if scenario is FakeTrackingScenario.DELIVERED:
                raw.append(
                    _event(
                        4,
                        ShipmentStatus.DELIVERED,
                        "delivered",
                        "Delivered",
                        datetime(2026, 1, 8, 11, 0, tzinfo=UTC),
                    )
                )
                status, code = ShipmentStatus.DELIVERED, "delivered"
            elif scenario is FakeTrackingScenario.UNKNOWN_CODE:
                raw.append(
                    _event(
                        4,
                        ShipmentStatus.UNKNOWN,
                        "zz_custom_code",
                        "Unmapped carrier event",
                        datetime(2026, 1, 7, 8, 0, tzinfo=UTC),
                    )
                )
                status, code = ShipmentStatus.UNKNOWN, "zz_custom_code"
                warnings = (
                    Issue(
                        code="unmapped_status",
                        message="provider status code has no known mapping",
                        severity=Severity.WARNING,
                        source=IssueSource.ADAPTER,
                    ),
                )
        return TrackingSnapshot(
            ref=ref,
            status=status,
            provider_status_code=code,
            events=normalize_events(raw),
            retrieved_at=self.clock(),
            warnings=warnings,
        )

    async def aget_status(self, ref: TrackingRef) -> TrackingSnapshot:
        await asyncio.sleep(0)
        return self.get_status(ref)
