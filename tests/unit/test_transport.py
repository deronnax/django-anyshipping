"""Transport policy, identical in sync and async modes (mocked at the transport boundary)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from decimal import Decimal
from typing import Any

import pytest

from tests.conftest import require_optional

require_optional("httpx")

import httpx  # noqa: E402

from anyshipping import (  # noqa: E402
    ConfigurationError,
    DocumentLocator,
    InvalidRequest,
    Operation,
    OperationOutcomeUnknown,
    ProviderProtocolError,
    ProviderUnavailable,
)
from anyshipping.config import HttpSettings  # noqa: E402
from anyshipping.transport import (  # noqa: E402
    AsyncTransport,
    HttpRequest,
    HttpResponse,
    SyncTransport,
    _Core,
    afetch_document,
    fetch_document,
    parse_json,
    parse_retry_after,
    path_segment,
)

pytestmark = pytest.mark.unit
MODES = pytest.mark.parametrize("mode", ["sync", "async"])

READ = HttpRequest("GET", "/things/1", Operation.GET_PURCHASE, safe_read=True, mutating=False)
BUY = HttpRequest("POST", "/things/1/buy", Operation.PURCHASE, json_body={"x": Decimal("1.50")})
QUOTE = HttpRequest("POST", "/things", Operation.QUOTE, mutating=False)


class FakeTime:
    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    async def asleep(self, seconds: float) -> None:
        self.sleep(seconds)


def make(
    handler: Callable[[httpx.Request], httpx.Response],
    mode: str,
    t: FakeTime | None = None,
    **settings: Any,
) -> tuple[Any, FakeTime]:
    t = t or FakeTime()
    core = _Core(
        provider="acme",
        base_url="https://api.acme.example/v1",
        auth_headers=lambda: {"Authorization": "Bearer sk_secret"},
        settings=HttpSettings(**settings),
        request_id_header="X-Request-Id",
        monotonic=t.monotonic,
        wall_clock=lambda: 0.0,
    )
    mock = httpx.MockTransport(handler)
    if mode == "sync":
        return SyncTransport(core, client=httpx.Client(transport=mock), sleep=t.sleep), t
    return AsyncTransport(core, client=httpx.AsyncClient(transport=mock), sleep=t.asleep), t


async def send(transport: Any, req: HttpRequest, mode: str) -> HttpResponse:
    deadline = transport._core.monotonic() + transport._core.settings.total_timeout
    if mode == "sync":
        return transport.send(req, deadline)  # type: ignore[no-any-return]
    return await transport.send(req, deadline)  # type: ignore[no-any-return]


def responses(*items: httpx.Response | Exception) -> Callable[[httpx.Request], httpx.Response]:
    queue = list(items)
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    handler.seen = seen  # type: ignore[attr-defined]
    return handler


@MODES
async def test_request_building_and_headers(mode: str) -> None:
    h = responses(httpx.Response(200, json={"ok": True}, headers={"X-Request-Id": "rid-1"}))
    tr, _ = make(h, mode)
    resp = await send(tr, BUY, mode)
    sent = h.seen[0]  # type: ignore[attr-defined]
    assert str(sent.url) == "https://api.acme.example/v1/things/1/buy"
    assert sent.headers["authorization"] == "Bearer sk_secret"
    assert json.loads(sent.content) == {"x": "1.50"}  # Decimal sent as string, never float
    assert resp.request_id == "rid-1" and resp.header("x-request-id") == "rid-1"


@MODES
async def test_safe_read_retries_with_retry_after(mode: str) -> None:
    h = responses(
        httpx.Response(503),
        httpx.Response(429, headers={"Retry-After": "2"}),
        httpx.Response(200, json={}),
    )
    tr, t = make(h, mode)
    assert (await send(tr, READ, mode)).status == 200
    assert len(h.seen) == 3  # type: ignore[attr-defined]
    assert t.sleeps[1] == 2.0 and 0 <= t.sleeps[0] <= 0.5


@MODES
async def test_safe_read_gives_up_after_bounded_attempts(mode: str) -> None:
    h = responses(httpx.Response(503), httpx.Response(503), httpx.Response(503))
    tr, _ = make(h, mode)
    with pytest.raises(ProviderUnavailable) as info:
        await send(tr, READ, mode)
    assert info.value.code == "http_503"
    h429 = responses(*[httpx.Response(429, headers={"Retry-After": "1"})] * 3)
    tr, _ = make(h429, mode)
    assert (await send(tr, READ, mode)).status == 429  # adapter maps it (rate limited)


@MODES
async def test_retry_after_beyond_budget_stops(mode: str) -> None:
    h = responses(httpx.Response(429, headers={"Retry-After": "3600"}))
    tr, t = make(h, mode)
    assert (await send(tr, READ, mode)).status == 429
    assert t.sleeps == []


@MODES
@pytest.mark.parametrize("status", [500, 502, 503, 504, 408])
async def test_mutation_is_never_retried_and_ambiguous(mode: str, status: int) -> None:
    h = responses(httpx.Response(status))
    tr, t = make(h, mode)
    with pytest.raises(OperationOutcomeUnknown):
        await send(tr, BUY, mode)
    assert len(h.seen) == 1 and t.sleeps == []  # type: ignore[attr-defined]


@MODES
async def test_mutation_timeout_after_send_is_unknown_outcome(mode: str) -> None:
    h = responses(httpx.ReadTimeout("slow"))
    tr, _ = make(h, mode)
    with pytest.raises(OperationOutcomeUnknown) as info:
        await send(tr, BUY, mode)
    assert info.value.code == "transport_error" and info.value.operation == "purchase"


@MODES
async def test_connect_failure_is_safe_unavailable(mode: str) -> None:
    h = responses(httpx.ConnectError("refused"))
    tr, _ = make(h, mode)
    with pytest.raises(ProviderUnavailable) as info:
        await send(tr, BUY, mode)
    assert not isinstance(info.value, OperationOutcomeUnknown)
    assert info.value.code == "connect_failed"


@MODES
async def test_non_mutating_post_is_not_retried(mode: str) -> None:
    h = responses(httpx.ReadTimeout("slow"))
    tr, _ = make(h, mode)
    with pytest.raises(ProviderUnavailable) as info:
        await send(tr, QUOTE, mode)
    assert not isinstance(info.value, OperationOutcomeUnknown)
    assert len(h.seen) == 1  # type: ignore[attr-defined]


@MODES
async def test_read_transport_errors_are_retried(mode: str) -> None:
    h = responses(httpx.ReadError("reset"), httpx.ConnectTimeout("t"), httpx.Response(200, json={}))
    tr, _ = make(h, mode)
    assert (await send(tr, READ, mode)).status == 200
    h2 = responses(*[httpx.ReadError("reset")] * 3)
    tr, _ = make(h2, mode)
    with pytest.raises(ProviderUnavailable):
        await send(tr, READ, mode)


@MODES
async def test_deadline_exceeded(mode: str) -> None:
    h = responses(httpx.Response(200))
    tr, t = make(h, mode, total_timeout=1)
    t.now += 10
    deadline = 0.0
    with pytest.raises(OperationOutcomeUnknown) as info:
        if mode == "sync":
            tr.send(BUY, deadline)
        else:
            await tr.send(BUY, deadline)
    assert info.value.code == "deadline_exceeded"


@MODES
async def test_redirects_are_not_followed(mode: str) -> None:
    h = responses(httpx.Response(302, headers={"Location": "https://evil.example/"}))
    tr, _ = make(h, mode)
    with pytest.raises(ProviderProtocolError) as info:
        await send(tr, READ, mode)
    assert info.value.code == "unexpected_redirect"


@MODES
async def test_response_size_limit(mode: str) -> None:
    h = responses(httpx.Response(200, content=b"x" * 2000))
    tr, _ = make(h, mode, max_response_bytes=1000)
    with pytest.raises(ProviderProtocolError) as info:
        await send(tr, READ, mode)
    assert info.value.code == "response_too_large"


async def test_flow_driving_and_exception_injection() -> None:
    def flow():  # type: ignore[no-untyped-def]
        try:
            yield BUY
        except OperationOutcomeUnknown:
            resp = yield READ
            return ("reconciled", resp.status)
        return ("unexpected", 0)

    for mode in ("sync", "async"):
        h = responses(httpx.Response(500), httpx.Response(200, json={}))
        tr, _ = make(h, mode)
        result = tr.run(flow()) if mode == "sync" else await tr.run(flow())
        assert result == ("reconciled", 200)

    def no_io():  # type: ignore[no-untyped-def]
        return "done"
        yield  # pragma: no cover

    tr, _ = make(responses(), "sync")
    assert tr.run(no_io()) == "done"
    atr, _ = make(responses(), "async")
    assert await atr.run(no_io()) == "done"


async def test_injected_clients_are_not_closed_and_owned_ones_are() -> None:
    h = responses(httpx.Response(200, json={}))
    tr, _ = make(h, "sync")
    tr.close()
    assert not tr._client.is_closed
    with pytest.raises(ConfigurationError):
        tr.send(READ, 1e9)
    atr, _ = make(h, "async")
    await atr.aclose()
    assert not atr._client.is_closed
    core = make(h, "sync")[0]._core
    owned = SyncTransport(core)
    owned._get_client()
    owned.close()
    assert owned._client.is_closed
    aowned = AsyncTransport(core)
    aowned._get_client()
    assert aowned.is_open
    await aowned.aclose()
    assert aowned._client.is_closed and not aowned.is_open


def test_async_transport_refuses_a_second_event_loop() -> None:
    h = responses(httpx.Response(200, json={}), httpx.Response(200, json={}))
    tr, _ = make(h, "async")
    asyncio.run(tr.send(READ, 1e9))
    with pytest.raises(ConfigurationError) as info:
        asyncio.run(tr.send(READ, 1e9))
    assert info.value.code == "event_loop_mismatch"


async def test_cancellation_propagates_without_retry() -> None:
    started = asyncio.Event()

    async def slow(request: httpx.Request) -> httpx.Response:
        started.set()
        await asyncio.sleep(3600)
        raise AssertionError("unreachable")  # pragma: no cover

    core = make(responses(), "async")[0]._core
    tr = AsyncTransport(core, client=httpx.AsyncClient(transport=httpx.MockTransport(slow)))
    task = asyncio.create_task(tr.send(BUY, core.monotonic() + 60))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_async_hard_timeout_maps_to_outcome_unknown() -> None:
    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(3600)
        raise AssertionError("unreachable")  # pragma: no cover

    import time

    core = _Core(
        provider="acme",
        base_url="https://api.acme.example",
        auth_headers=dict,
        settings=HttpSettings(total_timeout=0.05),
        monotonic=time.monotonic,
    )
    tr = AsyncTransport(core, client=httpx.AsyncClient(transport=httpx.MockTransport(slow)))

    def flow():  # type: ignore[no-untyped-def]
        yield BUY

    with pytest.raises(OperationOutcomeUnknown):
        await tr.run(flow())


def test_helpers() -> None:
    assert path_segment("shp_ABC-1.2~x") == "shp_ABC-1.2~x"
    for bad in ("", "a/b", "../x", "a b", "a%2F", "a?b"):
        with pytest.raises(InvalidRequest):
            path_segment(bad)
    with pytest.raises(ValueError, match="path"):
        HttpRequest("GET", "https://evil.example/x", Operation.QUOTE)
    with pytest.raises(ValueError, match="path"):
        HttpRequest("GET", "/a/../b", Operation.QUOTE)
    with pytest.raises(ValueError, match="mutating"):
        HttpRequest("GET", "/a", Operation.QUOTE, safe_read=True)
    with pytest.raises(ConfigurationError):
        _Core(
            provider="x",
            base_url="http://insecure.example",
            auth_headers=dict,
            settings=HttpSettings(),
        )
    assert parse_retry_after("5", now=0) == 5
    assert parse_retry_after("Thu, 01 Jan 1970 00:00:10 GMT", now=0) == 10
    assert parse_retry_after("garbage", now=0) is None
    assert parse_retry_after(None, now=0) is None
    resp = HttpResponse(200, {}, b'{"a": 1.10}')
    assert parse_json(resp, provider="x", operation=Operation.QUOTE) == {"a": Decimal("1.10")}
    with pytest.raises(ProviderProtocolError):
        parse_json(HttpResponse(200, {}, b"<html>"), provider="x", operation=Operation.QUOTE)


@MODES
async def test_document_fetch_is_allow_listed(mode: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "files.example.invalid":
            return httpx.Response(
                200, content=b"%PDF-synthetic", headers={"content-type": "application/pdf"}
            )
        return httpx.Response(302, headers={"Location": "https://elsewhere.example/"})

    allowed = frozenset({"files.example.invalid"})

    async def fetch(url: str, **kw: Any) -> Any:
        loc = DocumentLocator(url=url)
        if mode == "sync":
            with httpx.Client(transport=httpx.MockTransport(handler)) as c:
                return fetch_document(c, loc, allowed_hosts=allowed, **kw)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await afetch_document(c, loc, allowed_hosts=allowed, **kw)

    doc = await fetch("https://files.example.invalid/l.pdf")
    assert doc.content == b"%PDF-synthetic" and doc.media_type == "application/pdf"
    for bad in (
        "http://files.example.invalid/l.pdf",
        "https://evil.example/l.pdf",
        "https://user:pw@files.example.invalid/l.pdf",
        "https://files.example.invalid:8443/",
    ):
        with pytest.raises(InvalidRequest):
            await fetch(bad)
    with pytest.raises(ProviderProtocolError):
        await fetch("https://files.example.invalid/l.pdf", max_bytes=4)
    allowed = frozenset({"files.example.invalid", "redirect.example.invalid"})
    with pytest.raises(ProviderUnavailable):
        await fetch("https://redirect.example.invalid/l.pdf")


@MODES
async def test_transport_errors_are_chained_without_secrets(mode: str) -> None:
    tr, _ = make(responses(httpx.ReadTimeout("slow")), mode)
    with pytest.raises(OperationOutcomeUnknown) as info:
        await send(tr, BUY, mode)
    assert isinstance(info.value.__cause__, httpx.ReadTimeout)
    assert "sk_secret" not in str(info.value) and "sk_secret" not in repr(info.value.__cause__)
