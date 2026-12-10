"""Tracking backend contracts (independent from shipping backends).

``get_status`` / ``aget_status`` are read-only. Registering a tracker (which may consume paid
quota) is a separate, explicit operation, unsupported by default.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, ClassVar

from anyshipping._backend import Backend, HttpMixin, run_in_thread
from anyshipping.capabilities import AsyncSupport
from anyshipping.enums import Operation
from anyshipping.errors import UnsupportedOperation

if TYPE_CHECKING:
    from anyshipping.models import TrackingEvent, TrackingRef, TrackingSnapshot, TrackingUpdate
    from anyshipping.transport import Flow

__all__ = [
    "HttpTrackingBackend",
    "SyncTrackingBackend",
    "TrackingBackend",
    "normalize_events",
]


def normalize_events(events: Iterable[TrackingEvent]) -> tuple[TrackingEvent, ...]:
    """Deduplicate and order events deterministically.

    * Events with the same ``event_id`` are collapsed (first occurrence wins); events without an
      ID are collapsed only when entirely identical.
    * If every event has a ``sequence``, events are sorted by it (oldest first). Otherwise the
      provider order is preserved: aware and carrier-local timestamps cannot be compared safely.
    """
    seen_ids: set[str] = set()
    unique: list[TrackingEvent] = []
    for event in events:
        if event.event_id is not None:
            if event.event_id in seen_ids:
                continue
            seen_ids.add(event.event_id)
        elif event in unique:
            continue
        unique.append(event)
    if unique and all(e.sequence is not None for e in unique):
        unique.sort(key=lambda e: e.sequence or 0)
    return tuple(unique)


class TrackingBackend(Backend, ABC):
    @abstractmethod
    def get_status(self, ref: TrackingRef) -> TrackingSnapshot: ...

    @abstractmethod
    async def aget_status(self, ref: TrackingRef) -> TrackingSnapshot: ...

    def register_tracker(
        self, tracking_number: str, *, carrier: str | None, idempotency_key: str
    ) -> TrackingRef:
        """Create a provider tracker. May incur charges; never called implicitly."""
        raise UnsupportedOperation(
            "tracker registration is not implemented by this backend",
            provider=self.identity.provider,
            operation=Operation.REGISTER_TRACKER,
        )

    async def aregister_tracker(
        self, tracking_number: str, *, carrier: str | None, idempotency_key: str
    ) -> TrackingRef:
        return self.register_tracker(
            tracking_number, carrier=carrier, idempotency_key=idempotency_key
        )

    def verify_webhook(self, headers: Mapping[str, str]) -> None:
        """Authenticate an inbound webhook request, or raise
        :class:`~anyshipping.errors.WebhookAuthenticationError`.

        Must not read the body, perform I/O or leak which check failed. Kept separate from
        :meth:`parse_webhook` so that unauthenticated bodies are never parsed.
        """
        raise UnsupportedOperation(
            "webhooks are not implemented by this backend",
            provider=self.identity.provider,
            operation=Operation.WEBHOOK_VERIFICATION,
        )

    def parse_webhook(self, body: bytes) -> tuple[TrackingUpdate, ...]:
        """Parse an already verified webhook body. Pure computation, no I/O."""
        raise UnsupportedOperation(
            "webhooks are not implemented by this backend",
            provider=self.identity.provider,
            operation=Operation.WEBHOOK_VERIFICATION,
        )


class SyncTrackingBackend(TrackingBackend):
    """Base for sync-only tracking plugins (thread-based ``a*`` wrappers)."""

    async_support: ClassVar[AsyncSupport] = AsyncSupport.THREAD_WRAPPER

    async def aget_status(self, ref: TrackingRef) -> TrackingSnapshot:
        return await run_in_thread(lambda: self.get_status(ref))

    async def aregister_tracker(
        self, tracking_number: str, *, carrier: str | None, idempotency_key: str
    ) -> TrackingRef:
        return await run_in_thread(
            lambda: self.register_tracker(
                tracking_number, carrier=carrier, idempotency_key=idempotency_key
            )
        )


class HttpTrackingBackend(HttpMixin, TrackingBackend):
    @abstractmethod
    def status_flow(self, ref: TrackingRef) -> Flow[TrackingSnapshot]: ...

    def get_status(self, ref: TrackingRef) -> TrackingSnapshot:
        return self._run(self.status_flow(ref))

    async def aget_status(self, ref: TrackingRef) -> TrackingSnapshot:
        return await self._arun(self.status_flow(ref))
