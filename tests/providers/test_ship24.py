from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from tests.conftest import FrozenClock, require_optional

require_optional("httpx")

from anyshipping import (  # noqa: E402
    ConfigurationError,
    Environment,
    InvalidRequest,
    Operation,
    ProviderAuthenticationError,
    ProviderPermissionError,
    ProviderRateLimited,
    ShipmentStatus,
    TrackingClient,
    TrackingRef,
)
from anyshipping.testing.contracts import call  # noqa: E402
from anyshipping.tracking.ship24 import MILESTONES, parse_occurrence  # noqa: E402
from tests.contracts.harnesses import ship24_router  # noqa: E402
from tests.support.http_mock import Route, Router, fx  # noqa: E402

pytestmark = pytest.mark.provider
MODES = pytest.mark.parametrize("mode", ["sync", "async"])
KEY = "ship24-synthetic-key"
BY_ID = TrackingRef(
    provider="ship24",
    account="observability",
    environment=Environment.LIVE,
    tracker_id="trk-synthetic-1",
)
BY_NUMBER = TrackingRef(
    provider="ship24",
    account="observability",
    environment=Environment.LIVE,
    tracking_number="SYNTH24000001",
)


def client(router: Router, **options: object) -> TrackingClient:
    sync, asyncc = router.clients()
    return TrackingClient.from_dsn(
        "ship24://observability?mode=live",
        allow_live=True,
        options={"api_key": KEY, **options},
        http_client=sync,
        async_http_client=asyncc,
        clock=FrozenClock(),
    )


def test_no_test_environment_and_live_needs_authorization() -> None:
    with pytest.raises(ConfigurationError) as info:
        TrackingClient.from_dsn("ship24://observability", options={"api_key": KEY})
    assert info.value.code == "environment_unsupported"
    with pytest.raises(ConfigurationError):
        TrackingClient.from_dsn("ship24://observability?mode=live", options={"api_key": KEY})


@MODES
async def test_results_by_tracker_id(mode: str) -> None:
    r = ship24_router()
    snap = await call(client(r), mode, "get_status", BY_ID)
    sent = r.requests[0]
    assert sent.method == "GET"
    assert sent.url.path == "/public/v1/trackers/trk-synthetic-1/results"
    assert sent.headers["authorization"] == f"Bearer {KEY}"
    assert snap.status is ShipmentStatus.IN_TRANSIT
    assert snap.provider_status_code == "transit_departure"
    assert [e.event_id for e in snap.events] == [
        "evt-1",
        "evt-2",
        "evt-3",
        "evt-4",
    ]  # deduped, oldest first
    first, second, third, fourth = snap.events
    assert first.occurred_local == date(2026, 1, 4) and first.occurred_at is None
    assert first.status is ShipmentStatus.PRE_TRANSIT
    assert second.occurred_at == datetime(2026, 1, 5, 9, 0, tzinfo=UTC)
    assert third.occurred_local == datetime(2026, 1, 5, 17, 30) and third.occurred_at is None
    assert fourth.occurred_at == datetime(2026, 1, 6, 6, 15, tzinfo=UTC)
    assert snap.estimated_delivery == date(2026, 1, 8)
    assert r.calls[Operation.REGISTER_TRACKER] == 0


@MODES
async def test_search_by_number_resolves_tracker(mode: str) -> None:
    r = ship24_router()
    snap = await call(client(r), mode, "get_status", BY_NUMBER)
    assert r.requests[0].url.path == "/public/v1/trackers/search/SYNTH24000001/results"
    assert snap.ref.tracker_id == "trk-synthetic-1"


@MODES
async def test_empty_ambiguous_returned_unknown(mode: str) -> None:
    empty = await call(client(ship24_router("results_empty")), mode, "get_status", BY_NUMBER)
    assert empty.status is ShipmentStatus.UNKNOWN and empty.warnings[0].code == "no_tracker"
    with pytest.raises(InvalidRequest) as info:
        await call(client(ship24_router("results_multiple")), mode, "get_status", BY_NUMBER)
    assert info.value.code == "ambiguous_tracking_reference"
    returned = await call(client(ship24_router("results_returned")), mode, "get_status", BY_ID)
    assert returned.status is ShipmentStatus.RETURN_TO_SENDER
    assert returned.events[-1].status is ShipmentStatus.RETURN_TO_SENDER
    unknown = await call(
        client(ship24_router("results_unknown_milestone")), mode, "get_status", BY_ID
    )
    assert unknown.status is ShipmentStatus.UNKNOWN
    assert unknown.warnings[0].code == "unmapped_status"


@MODES
async def test_errors(mode: str) -> None:
    r = Router([Route("GET", r".*", Operation.TRACK, fx("ship24", "error_401"))])
    with pytest.raises(ProviderAuthenticationError) as info:
        await call(client(r), mode, "get_status", BY_ID)
    assert info.value.code == "auth_invalid_api_key" and KEY not in str(info.value)
    r = Router(
        [
            Route(
                "GET",
                r".*",
                Operation.TRACK,
                fx(
                    "ship24",
                    "error_401",
                    status=403,
                    body={"errors": [{"code": "quota_limit_reached", "message": "x"}]},
                ),
            )
        ]
    )
    with pytest.raises(ProviderPermissionError):
        await call(client(r), mode, "get_status", BY_ID)
    r = Router([Route("GET", r".*", Operation.TRACK, [fx("ship24", "error_429")] * 2)])
    c = client(r, max_read_attempts=2)
    slept: list[float] = []
    c.backend._sync_transport()._sleep = slept.append  # type: ignore[attr-defined]

    async def asleep(s: float) -> None:
        slept.append(s)

    c.backend._async_transport()._sleep = asleep  # type: ignore[attr-defined]
    with pytest.raises(ProviderRateLimited) as rl:
        await call(c, mode, "get_status", BY_ID)
    assert rl.value.retry_after == 2 and slept == [2.0] and r.calls[Operation.TRACK] == 2


async def test_identifier_injection_rejected_before_io() -> None:
    r = ship24_router()
    bad = BY_NUMBER.model_copy(update={"tracking_number": "../trackers"})
    with pytest.raises(InvalidRequest):
        client(r).get_status(bad)
    assert r.requests == []


def test_occurrence_parsing() -> None:
    assert parse_occurrence("2021-03-04") == (None, date(2021, 3, 4))
    assert parse_occurrence("2021-03-04T17:12:57") == (None, datetime(2021, 3, 4, 17, 12, 57))
    assert parse_occurrence("2021-03-04T10:12:57+02:00")[0] == datetime(
        2021, 3, 4, 8, 12, 57, tzinfo=UTC
    )
    assert parse_occurrence("2021-03-04T10:12:57.000Z")[0] == datetime(
        2021, 3, 4, 10, 12, 57, tzinfo=UTC
    )
    assert parse_occurrence("not a date") == (None, None)
    assert parse_occurrence(None) == (None, None)
    assert set(MILESTONES) == {
        "pending",
        "info_received",
        "in_transit",
        "out_for_delivery",
        "failed_attempt",
        "available_for_pickup",
        "delivered",
        "exception",
    }
