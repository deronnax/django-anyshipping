"""Optional Django Tasks integration (requires Django >= 6.0).

Django Tasks provides *background execution* only. It is not async network I/O (use the
``a*`` client methods for that), not periodic scheduling (use cron, your task backend's
scheduler or another host mechanism), and not webhook processing. Django itself ships no
production worker: configure a third-party ``TASKS`` backend.

Only read-only, idempotent operations are provided as tasks. There is deliberately no purchase
or refund task: paid operations must follow the host's explicit authorization and persisted
idempotency flow. A host may define its own task that calls ``client.purchase`` after loading its
persisted, authorized intent - and must handle ``PurchaseOutcomeUnknown`` by reconciliation,
never by re-enqueueing the purchase.

Arguments and return values are JSON (Django round-trips them through ``json``): pass
``ref.model_dump(mode="json")`` and rebuild results with ``Model.model_validate(value)``.
Persisting results and scheduling refreshes remain the host application's responsibility.
"""

from __future__ import annotations

from typing import Any

import django
from django.core.exceptions import ImproperlyConfigured

if django.VERSION < (6, 0):  # pragma: no cover - exercised on Django 5.2 CI jobs
    raise ImproperlyConfigured("anyshipping.contrib.django.tasks requires Django >= 6.0")

from django.tasks import task

from anyshipping.contrib.django.connections import get_shipping_client, get_tracking_client
from anyshipping.models import ProviderRef, TrackingRef

__all__ = ["reconcile_purchase", "refresh_tracking"]


@task()
def refresh_tracking(alias: str, ref: dict[str, Any]) -> dict[str, Any]:
    """Read the current tracking snapshot (read-only; never registers a tracker)."""
    tracking_ref = TrackingRef.model_validate(ref)
    with get_tracking_client(alias) as client:
        return client.get_status(tracking_ref).model_dump(mode="json")


@task()
def reconcile_purchase(alias: str, ref: dict[str, Any]) -> dict[str, Any]:
    """Read the current purchase state, e.g. after ``PENDING`` or an unknown outcome."""
    provider_ref = ProviderRef.model_validate(ref)
    with get_shipping_client(alias) as client:
        return client.get_purchase(provider_ref).model_dump(mode="json")
