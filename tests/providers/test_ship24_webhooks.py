"""Ship24 inbound webhooks: authentication first, then parsing (synthetic fixtures only)."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from tests.conftest import FIXED_NOW, FrozenClock, require_optional

require_optional("httpx")

from anyshipping import (  # noqa: E402
    ConfigurationError,
    Environment,
    Operation,
    ProviderProtocolError,
    ShipmentStatus,
    TrackingClient,
    WebhookAuthenticationError,
)
from tests.support.http_mock import load_fixture  # noqa: E402

pytestmark = pytest.mark.provider
SECRET = "ship24-synthetic-webhook-secret"
NEW_SECRET = "ship24-synthetic-webhook-secret-next"
AUTH = {"Authorization": f"Bearer {SECRET}"}


def client(**options: object) -> TrackingClient:
    return TrackingClient.from_dsn(
        "ship24://observability?mode=live",
        allow_live=True,
        options={"api_key": "ship24-synthetic-key", "webhook_secrets": [SECRET], **options},
        clock=FrozenClock(),
    )


def body(name: str) -> bytes:
    return json.dumps(load_fixture("ship24", name)["body"]).encode()


# -- authentication ---------------------------------------------------------------------------


def test_capability_is_declared() -> None:
    assert client().capabilities.supports(Operation.WEBHOOK_VERIFICATION)


@pytest.mark.parametrize(
    "headers",
    [
        AUTH,
        {"authorization": f"Bearer {SECRET}"},
        {"AUTHORIZATION": f"bearer {SECRET}"},
        {"Authorization": f"Bearer {NEW_SECRET}"},
    ],
)
def test_accepts_current_and_rotated_secret(headers: dict[str, str]) -> None:
    c = client(webhook_secrets=[SECRET, NEW_SECRET])
    assert len(c.receive_webhook(headers, body("webhook_events"))) == 1


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": ""},
        {"Authorization": "Bearer"},
        {"Authorization": f"Bearer {SECRET} "},
        {"Authorization": f"Bearer  {SECRET}"},
        {"Authorization": f"Basic {SECRET}"},
        {"Authorization": SECRET},
        {"Authorization": f"Bearer {SECRET[:-1]}"},
        {"Authorization": f"Bearer {NEW_SECRET}"},
        {"Authorization": "Bearer ünïcode"},
        {"Authorization": f"Bearer {SECRET}", "authorization": f"Bearer {SECRET}"},
        {"X-Authorization": f"Bearer {SECRET}"},
    ],
)
def test_rejects_unauthenticated_requests_without_parsing(headers: dict[str, str]) -> None:
    with pytest.raises(WebhookAuthenticationError) as info:
        client().receive_webhook(headers, b"\xff not even json")
    err = info.value
    assert err.code == "webhook_unauthorized"
    assert err.operation == Operation.WEBHOOK_VERIFICATION
    assert SECRET not in str(err) and SECRET not in repr(err)


def test_missing_secret_fails_closed() -> None:
    c = client(webhook_secrets=[])
    with pytest.raises(ConfigurationError) as info:
        c.receive_webhook(AUTH, body("webhook_events"))
    assert info.value.code == "webhook_secret_missing"


def test_single_secret_string_is_accepted() -> None:
    c = client(webhook_secrets=SECRET)
    assert c.receive_webhook(AUTH, body("webhook_events"))


@pytest.mark.parametrize(
    "secrets",
    [
        [SECRET, NEW_SECRET, "third-secret"],
        [SECRET, SECRET],
        [""],
        [f" {SECRET}"],
    ],
)
def test_invalid_secret_settings_are_rejected_without_values(secrets: list[str]) -> None:
    with pytest.raises(ConfigurationError) as info:
        client(webhook_secrets=secrets)
    assert info.value.code == "invalid_options"
    assert SECRET not in str(info.value)


def test_secrets_never_appear_in_settings_repr() -> None:
    backend = client(webhook_secrets=[SECRET, NEW_SECRET]).backend
    assert SECRET not in repr(backend.settings)
    assert NEW_SECRET not in str(backend.settings)


# -- parsing ----------------------------------------------------------------------------------


def test_tracking_events_message() -> None:
    (update,) = client().receive_webhook(AUTH, body("webhook_events"))
    assert update.ref.provider == "ship24"
    assert update.ref.account == "observability"
    assert update.ref.environment is Environment.LIVE
    assert update.ref.tracker_id == "trk-synthetic-1"
    assert update.ref.tracking_number == "SYNTH24000001"
    assert update.topic == "tracking/events"
    assert update.message_id == "msg-synthetic-1"
    assert update.generated_at == datetime(2026, 1, 7, 6, 0, 5, tzinfo=UTC)
    assert update.received_at == FIXED_NOW
    assert update.status is ShipmentStatus.OUT_FOR_DELIVERY
    assert update.provider_status_code == "delivery_out_for_delivery"
    assert update.warnings == ()
    (event,) = update.events
    assert event.event_id == "evt-5"
    assert event.status is ShipmentStatus.OUT_FOR_DELIVERY
    assert event.occurred_at == datetime(2026, 1, 7, 6, 45, tzinfo=UTC)
    assert event.sequence is None


def test_grouped_message_keeps_order_dedups_and_never_invents_offsets() -> None:
    first, second = client().receive_webhook(AUTH, body("webhook_grouped"))
    assert first.status is ShipmentStatus.DELIVERED
    assert [e.event_id for e in first.events] == ["evt-5", "evt-6"]
    delivered = first.events[1]
    assert delivered.occurred_at is None
    assert delivered.occurred_local == datetime(2026, 1, 7, 11, 2)

    assert second.ref.tracker_id == "trk-synthetic-2"
    assert second.events == ()
    assert second.status is ShipmentStatus.UNKNOWN
    assert second.provider_status_code == "teleported"
    assert [w.code for w in second.warnings] == ["unmapped_status"]


def test_other_topics_are_acknowledged_but_not_interpreted() -> None:
    (update,) = client().receive_webhook(AUTH, body("webhook_pod"))
    assert update.topic == "tracking/pod"
    assert update.status is None
    assert update.events == ()
    assert [w.code for w in update.warnings] == ["unsupported_topic"]
    assert "example.invalid" not in update.model_dump_json()


def _with(name: str, mutate: object) -> bytes:
    data = load_fixture("ship24", name)["body"]
    assert callable(mutate)
    mutate(data["trackings"][0])
    return json.dumps(data).encode()


def test_missing_shipment_and_metadata() -> None:
    def no_shipment(item: dict[str, object]) -> None:
        del item["shipment"]

    (update,) = client().receive_webhook(AUTH, _with("webhook_events", no_shipment))
    assert update.status is None
    assert update.provider_status_code is None
    assert len(update.events) == 1

    def no_metadata(item: dict[str, object]) -> None:
        del item["metadata"]

    (update,) = client().receive_webhook(AUTH, _with("webhook_events", no_metadata))
    assert update.topic == ""
    assert update.message_id is None
    assert update.generated_at is None
    assert [w.code for w in update.warnings] == ["unsupported_topic"]


def _no_tracker_ids(item: dict[str, object]) -> None:
    item["tracker"] = {"trackerId": None, "trackingNumber": ""}


def _events_not_a_list(item: dict[str, object]) -> None:
    item["events"] = {"eventId": "evt-5"}


def _tracker_missing(item: dict[str, object]) -> None:
    del item["tracker"]


@pytest.mark.parametrize(
    ("payload", "code"),
    [
        (b"\xff", "bad_json"),
        (b"{", "bad_json"),
        (b"[]", None),
        (b'{"trackings": []}', "no_trackings"),
        (b"{}", "no_trackings"),
        (b'{"trackings": {}}', None),
        (b'{"trackings": [1]}', None),
        (_with("webhook_events", _no_tracker_ids), "missing_tracker_id"),
        (_with("webhook_events", _events_not_a_list), None),
        (_with("webhook_events", _tracker_missing), None),
    ],
)
def test_malformed_bodies_raise_protocol_errors(payload: bytes, code: str | None) -> None:
    with pytest.raises(ProviderProtocolError) as info:
        client().receive_webhook(AUTH, payload)
    if code is not None:
        assert info.value.code == code


def test_body_size_is_limited() -> None:
    with pytest.raises(ProviderProtocolError) as info:
        client(max_webhook_bytes=100).receive_webhook(AUTH, body("webhook_events"))
    assert info.value.code == "webhook_too_large"
