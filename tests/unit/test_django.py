"""Django integration (Django 5.2 LTS+; Tasks require Django 6.0+)."""

from __future__ import annotations

import pytest

from tests.conftest import require_optional

require_optional("django")

import django  # noqa: E402
from django.conf import settings  # noqa: E402

pytestmark = [pytest.mark.unit, pytest.mark.django]

if not settings.configured:
    settings.configure(
        INSTALLED_APPS=["anyshipping.contrib.django"],
        SHIPPING_BACKENDS={"default": {"DSN": "fake://default"}},
        TRACKING_BACKENDS={"default": {"DSN": "fake://default"}},
        TASKS={"default": {"BACKEND": "django.tasks.backends.immediate.ImmediateBackend"}},
        USE_TZ=True,
    )
    django.setup()

from django.core.checks import run_checks  # noqa: E402
from django.test import override_settings  # noqa: E402

from anyshipping import ConfigurationError, Environment, PurchaseStatus, TrackingRef  # noqa: E402
from anyshipping.contrib.django import get_shipping_client, get_tracking_client  # noqa: E402
from anyshipping.testing.data import domestic_request  # noqa: E402


def _ids(messages: list[object]) -> list[str]:
    return sorted(m.id for m in messages if m.id and m.id.startswith("anyshipping"))  # type: ignore[attr-defined]


def test_default_alias_and_sync_async_usage() -> None:
    with get_shipping_client() as client:
        req = domestic_request()
        quote = client.quote(req).quotes[0]
        assert (
            client.purchase(req, quote, idempotency_key="intent-0001").status
            is PurchaseStatus.PURCHASED
        )


async def test_async_usage() -> None:
    async with get_shipping_client("default") as client:
        assert (await client.aquote(domestic_request())).quotes


def test_override_settings_without_stale_cache() -> None:
    with (
        override_settings(
            SHIPPING_BACKENDS={
                "default": {"DSN": "fake://other", "OPTIONS": {"scenario": "no_rates"}}
            }
        ),
        get_shipping_client() as client,
    ):
        assert client.identity.account == "other"
        assert client.quote(domestic_request()).quotes == ()
    with get_shipping_client() as client:
        assert client.identity.account == "default"


@pytest.mark.parametrize(
    "value",
    [
        None,
        {"default": "fake://default"},
        {"default": {"DSN": "fake://x", "EXTRA": 1}},
        {"default": {"DSN": "fake://x", "OPTIONS": []}},
        {"default": {"DSN": "fake://x", "ALLOW_LIVE": "yes"}},
        {"default": {"DSN": 1}},
        {"default": {"DSN": "fake://x", "QUOTE_MAX_AGE_SECONDS": -1}},
    ],
)
def test_invalid_settings_raise(value: object) -> None:
    with override_settings(SHIPPING_BACKENDS=value), pytest.raises(ConfigurationError):
        get_shipping_client()


def test_unknown_alias_and_options() -> None:
    with pytest.raises(ConfigurationError):
        get_shipping_client("missing")
    with override_settings(
        SHIPPING_BACKENDS={"default": {"DSN": "fake://x", "QUOTE_MAX_AGE_SECONDS": 60}}
    ):
        assert get_shipping_client().backend.config.quote_max_age.total_seconds() == 60  # type: ignore[union-attr]


def test_checks_pass_for_valid_settings() -> None:
    assert _ids(run_checks(tags=["anyshipping"])) == []


def test_checks_report_problems_without_secrets() -> None:
    secret = "sk_live_supersecret"
    bad = {
        "a": "not a dict",
        "b": {"DSN": "fake://x", "OPTIONS": "nope", "ALLOW_LIVE": "yes", "TYPO": 1},
        "c": {"DSN": f"fake://{secret}@x"},
        "d": {"DSN": "unknown://x", "OPTIONS": {"api_key": secret}},
        "e": {"DSN": "fake://x?mode=live"},
    }
    with override_settings(SHIPPING_BACKENDS=bad, TRACKING_BACKENDS=[]):
        messages = run_checks(tags=["anyshipping"])
    assert _ids(messages) == [
        "anyshipping.E001",
        "anyshipping.E002",
        "anyshipping.E002",
        "anyshipping.E003",
        "anyshipping.E004",
        "anyshipping.E006",
        "anyshipping.E007",
        "anyshipping.E008",
    ]
    assert all(secret not in str(m) for m in messages)
    with override_settings(ANYSHIPPING_SHIPPING_ALLOWLIST=["easypost"]):
        assert _ids(run_checks(tags=["anyshipping"])) == ["anyshipping.E004"]


def test_tracking_client() -> None:
    ref = TrackingRef(
        provider="fake", account="default", environment=Environment.TEST, tracking_number="FAKE1"
    )
    with get_tracking_client() as client:
        assert client.get_status(ref).events


@pytest.mark.skipif(django.VERSION < (6, 0), reason="Django Tasks requires Django >= 6.0")
def test_tasks_are_read_only_and_json_roundtrip() -> None:
    from anyshipping.contrib.django import tasks

    ref = TrackingRef(
        provider="fake", account="default", environment=Environment.TEST, tracking_number="FAKE1"
    )
    result = tasks.refresh_tracking.enqueue("default", ref.model_dump(mode="json"))
    assert result.status == "SUCCESSFUL"
    from anyshipping import TrackingSnapshot

    snapshot = TrackingSnapshot.model_validate(result.return_value)
    assert snapshot.ref == ref
    with get_shipping_client() as client:
        req = domestic_request()
        purchase = client.purchase(req, client.quote(req).quotes[0], idempotency_key="intent-0001")
    # A new backend instance does not know the purchase: reconciliation surfaces the provider error.
    failed = tasks.reconcile_purchase.enqueue("default", purchase.ref.model_dump(mode="json"))
    assert failed.status == "FAILED"
    assert not hasattr(tasks, "purchase")


@pytest.mark.skipif(django.VERSION >= (6, 0), reason="only relevant on Django < 6.0")
def test_tasks_module_requires_django_6() -> None:  # pragma: no cover - Django 5.2 job
    from django.core.exceptions import ImproperlyConfigured

    with pytest.raises(ImproperlyConfigured):
        import anyshipping.contrib.django.tasks  # noqa: F401


def test_readme_webhook_view_with_django_request_headers() -> None:
    """The README's Ship24 view: Django's case-insensitive ``request.headers`` works as is."""
    require_optional("httpx")
    import json

    from django.http import HttpRequest, HttpResponse
    from django.test import RequestFactory

    from anyshipping import ProviderProtocolError, ShipmentStatus, WebhookAuthenticationError
    from tests.support.http_mock import load_fixture

    secret = "ship24-synthetic-webhook-secret"
    stored: list[object] = []

    def ship24_webhook(request: HttpRequest) -> HttpResponse:
        with get_tracking_client("default") as client:
            try:
                updates = client.receive_webhook(request.headers, request.body)
            except WebhookAuthenticationError:
                return HttpResponse(status=401)
            except ProviderProtocolError:
                return HttpResponse(status=400)
        stored.extend(updates)
        return HttpResponse(status=204)

    body = json.dumps(load_fixture("ship24", "webhook_events")["body"])
    factory = RequestFactory()
    tracking = {
        "default": {
            "DSN": "ship24://observability?mode=live",
            "ALLOW_LIVE": True,
            "OPTIONS": {"api_key": "ship24-synthetic-key", "webhook_secrets": [secret]},
        }
    }
    with override_settings(TRACKING_BACKENDS=tracking):

        def post(content: str, auth: str | None) -> int:
            extra = {"HTTP_AUTHORIZATION": auth} if auth is not None else {}
            request = factory.post("/hooks/ship24", content, "application/json", **extra)
            return ship24_webhook(request).status_code

        assert post(body, None) == 401
        assert post(body, "Bearer wrong-secret") == 401
        assert post("{", f"Bearer {secret}") == 400
        assert stored == []
        assert post(body, f"Bearer {secret}") == 204
    (update,) = stored
    assert update.status is ShipmentStatus.OUT_FOR_DELIVERY  # type: ignore[attr-defined]
