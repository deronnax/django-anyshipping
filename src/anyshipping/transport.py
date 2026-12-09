"""HTTP transport shared by sync and async adapters (requires the ``http`` extra).

Adapters are written *sans-I/O*: each operation is a generator ("flow") that yields
:class:`HttpRequest` objects and receives :class:`HttpResponse` objects, then returns a domain
result. The same flow is driven either by :class:`SyncTransport` (``httpx.Client``) or by
:class:`AsyncTransport` (``httpx.AsyncClient``), so serialization, validation and parsing exist
exactly once per provider.

Policy implemented here (identical in both modes):

* explicit connect/read/write/pool timeouts plus a total deadline per operation;
* redirects are never followed; responses are size-limited;
* retries with full jitter and ``Retry-After`` **only** for requests flagged ``safe_read``;
* a mutating request is attempted exactly once; if its outcome is ambiguous (timeout after
  sending, broken connection, 5xx) :class:`OperationOutcomeUnknown` is raised;
* logs contain method, path, status, attempt and duration, never headers or bodies.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import time
from collections.abc import Awaitable, Callable, Generator, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from email.utils import parsedate_to_datetime
from typing import Literal
from urllib.parse import urlsplit

import httpx

from anyshipping.config import HttpSettings
from anyshipping.enums import Operation
from anyshipping.errors import (
    ConfigurationError,
    InvalidRequest,
    OperationOutcomeUnknown,
    ProviderProtocolError,
    ProviderUnavailable,
    ShippingError,
)
from anyshipping.models import DocumentLocator

__all__ = [
    "AsyncTransport",
    "Flow",
    "HttpRequest",
    "HttpResponse",
    "SyncTransport",
    "afetch_document",
    "fetch_document",
    "parse_json",
    "path_segment",
]

logger = logging.getLogger("anyshipping.transport")

type Flow[T] = Generator[HttpRequest, HttpResponse, T]

_RETRYABLE_STATUSES = frozenset({429, 502, 503, 504})
_SEGMENT = re.compile(r"[A-Za-z0-9._~-]{1,200}")
_NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)


@dataclass(frozen=True, slots=True)
class HttpRequest:
    method: Literal["GET", "POST", "DELETE"]
    path: str
    """Path relative to the adapter's fixed base URL; dynamic segments via :func:`path_segment`."""
    operation: Operation
    json_body: object | None = None
    params: Mapping[str, str] | None = None
    safe_read: bool = False
    """Documented side-effect-free read: eligible for bounded retries."""
    mutating: bool = True
    """Ambiguous failures raise :class:`OperationOutcomeUnknown` when True."""

    def __post_init__(self) -> None:
        if not self.path.startswith("/") or "://" in self.path or ".." in self.path:
            raise ValueError("request path must be a relative absolute-path without traversal")
        if self.safe_read and self.mutating:
            raise ValueError("a safe read cannot be mutating")


@dataclass(frozen=True, slots=True)
class HttpResponse:
    status: int
    headers: Mapping[str, str]
    content: bytes = field(repr=False)
    request_id: str | None = None

    def header(self, name: str) -> str | None:
        return self.headers.get(name.lower())


def path_segment(value: str) -> str:
    """Validate a dynamic path segment (provider IDs, tracking numbers).

    Only RFC 3986 unreserved characters are allowed, so no encoding is needed and no value can
    alter the request path.
    """
    if not _SEGMENT.fullmatch(value):
        raise InvalidRequest(
            "identifier contains characters that cannot be used in a provider path",
            code="invalid_identifier",
        )
    return value


def _json_default(value: object) -> object:
    if isinstance(value, Decimal):
        return str(value)
    raise TypeError(f"not JSON serializable: {type(value).__name__}")


def parse_json(response: HttpResponse, *, provider: str, operation: Operation) -> object:
    """Parse a JSON body with floats as :class:`~decimal.Decimal`."""
    try:
        return json.loads(response.content, parse_float=Decimal)
    except (ValueError, UnicodeDecodeError):
        raise ProviderProtocolError(
            "response is not valid JSON",
            provider=provider,
            operation=operation,
            code="malformed_json",
            request_id=response.request_id,
        ) from None


def parse_retry_after(value: str | None, *, now: float) -> float | None:
    """Parse ``Retry-After`` (delta-seconds or HTTP-date) into seconds."""
    if value is None:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return None
    if when.tzinfo is None:
        return None
    return max(0.0, when.timestamp() - now)


class _Core:
    """Mode-independent request building and retry decisions."""

    def __init__(
        self,
        *,
        provider: str,
        base_url: str,
        auth_headers: Callable[[], Mapping[str, str]],
        settings: HttpSettings,
        request_id_header: str | None = None,
        extra_headers: Mapping[str, str] | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        rng: random.Random | None = None,
    ) -> None:
        parts = urlsplit(base_url)
        if parts.scheme != "https" or not parts.hostname or parts.username or parts.query:
            raise ConfigurationError("adapter base URL must be a plain https URL")
        self.provider = provider
        self.base_url = base_url.rstrip("/")
        self.auth_headers = auth_headers
        self.settings = settings
        self.request_id_header = request_id_header.lower() if request_id_header else None
        self.extra_headers = dict(extra_headers or {})
        self.monotonic = monotonic
        self.wall_clock = wall_clock
        self.rng = rng or random.Random()  # noqa: S311 - jitter, not cryptography

    def timeout(self, remaining: float) -> httpx.Timeout:
        s = self.settings
        cap = max(remaining, 0.001)
        return httpx.Timeout(
            connect=min(s.connect_timeout, cap),
            read=min(s.read_timeout, cap),
            write=min(s.write_timeout, cap),
            pool=min(s.pool_timeout, cap),
        )

    def build(self, req: HttpRequest) -> tuple[str, dict[str, str], bytes | None]:
        headers = {"Accept": "application/json", "User-Agent": "anyshipping/0.1"}
        headers.update(self.extra_headers)
        headers.update(self.auth_headers())
        body: bytes | None = None
        if req.json_body is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(req.json_body, default=_json_default, separators=(",", ":")).encode()
        return self.base_url + req.path, headers, body

    def attempts(self, req: HttpRequest) -> int:
        return self.settings.max_read_attempts if req.safe_read else 1

    def backoff(self, attempt: int, retry_after: float | None, remaining: float) -> float | None:
        """Delay before the next attempt, or None if the budget does not allow one."""
        if retry_after is not None:
            delay = retry_after
        else:
            delay = self.rng.uniform(0, min(8.0, 0.5 * (2 ** (attempt - 1))))
        return delay if delay < remaining else None

    def to_response(self, status: int, headers: httpx.Headers, content: bytes) -> HttpResponse:
        lowered = {k.lower(): v for k, v in headers.items()}
        rid = lowered.get(self.request_id_header) if self.request_id_header else None
        return HttpResponse(status=status, headers=lowered, content=content, request_id=rid)

    def ambiguous(
        self, req: HttpRequest, reason: str, request_id: str | None = None
    ) -> ShippingError:
        if req.mutating:
            return OperationOutcomeUnknown(
                "the provider may or may not have applied this operation",
                provider=self.provider,
                operation=req.operation,
                code=reason,
                request_id=request_id,
            )
        return ProviderUnavailable(
            "provider unavailable",
            provider=self.provider,
            operation=req.operation,
            code=reason,
            request_id=request_id,
        )

    def not_sent(self, req: HttpRequest, reason: str) -> ShippingError:
        return ProviderUnavailable(
            "could not reach provider (request not sent)",
            provider=self.provider,
            operation=req.operation,
            code=reason,
        )

    def too_large(self, req: HttpRequest) -> ShippingError:
        return ProviderProtocolError(
            "response exceeds the configured size limit",
            provider=self.provider,
            operation=req.operation,
            code="response_too_large",
        )

    def check_final(self, req: HttpRequest, resp: HttpResponse) -> HttpResponse:
        if 300 <= resp.status < 400:
            raise ProviderProtocolError(
                "unexpected redirect (redirects are never followed)",
                provider=self.provider,
                operation=req.operation,
                code="unexpected_redirect",
                request_id=resp.request_id,
            )
        if resp.status >= 500 or resp.status == 408:
            raise self.ambiguous(req, f"http_{resp.status}", resp.request_id)
        return resp

    def after_attempt(
        self,
        req: HttpRequest,
        attempt: int,
        resp: HttpResponse | None,
        error: ShippingError | None,
        deadline: float,
    ) -> HttpResponse | float:
        """Return the final response, or the delay before the next attempt; raise otherwise."""
        last = attempt >= self.attempts(req)
        if resp is not None:
            if not (req.safe_read and resp.status in _RETRYABLE_STATUSES) or last:
                return self.check_final(req, resp)
            retry_after = parse_retry_after(resp.header("retry-after"), now=self.wall_clock())
        else:
            if error is None:  # pragma: no cover - defensive
                error = self.ambiguous(req, "transport_error")
            if not req.safe_read or last:
                raise error
            retry_after = None
        delay = self.backoff(attempt, retry_after, deadline - self.monotonic())
        if delay is None:
            if resp is not None:
                return self.check_final(req, resp)
            assert error is not None  # noqa: S101 - narrowed above
            raise error
        return delay

    def log(self, req: HttpRequest, status: int | str, attempt: int, started: float) -> None:
        logger.debug(
            "%s %s %s -> %s (attempt %d, %.0f ms)",
            self.provider,
            req.method,
            req.path,
            status,
            attempt,
            (self.monotonic() - started) * 1000,
        )


class SyncTransport:
    """Drives flows with an ``httpx.Client``. An injected client is never closed."""

    def __init__(
        self,
        core: _Core,
        *,
        client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._core = core
        self._client = client
        self._owns_client = client is None
        self._sleep = sleep
        self._closed = False

    def _get_client(self) -> httpx.Client:
        if self._closed:
            raise ConfigurationError("transport is closed", code="closed")
        if self._client is None:
            self._client = httpx.Client(follow_redirects=False)
        return self._client

    def run[T](self, flow: Flow[T]) -> T:
        deadline = self._core.monotonic() + self._core.settings.total_timeout
        try:
            req = next(flow)
        except StopIteration as stop:
            return stop.value  # type: ignore[no-any-return]
        while True:
            try:
                resp = self.send(req, deadline)
            except ShippingError as exc:
                try:
                    req = flow.throw(exc)
                except StopIteration as stop:
                    return stop.value  # type: ignore[no-any-return]
                continue
            try:
                req = flow.send(resp)
            except StopIteration as stop:
                return stop.value  # type: ignore[no-any-return]

    def send(self, req: HttpRequest, deadline: float) -> HttpResponse:
        core = self._core
        url, headers, body = core.build(req)
        attempt = 0
        while True:
            attempt += 1
            remaining = deadline - core.monotonic()
            if remaining <= 0:
                raise core.ambiguous(req, "deadline_exceeded")
            started = core.monotonic()
            resp: HttpResponse | None = None
            error: ShippingError | None = None
            try:
                resp = self._once(req, url, headers, body, core.timeout(remaining))
                core.log(req, resp.status, attempt, started)
            except _NOT_SENT as exc:
                core.log(req, type(exc).__name__, attempt, started)
                error = core.not_sent(req, "connect_failed")
                error.__cause__ = exc  # safe: httpx errors carry no credentials
            except httpx.TransportError as exc:
                core.log(req, type(exc).__name__, attempt, started)
                error = core.ambiguous(req, "transport_error")
                error.__cause__ = exc
            outcome = core.after_attempt(req, attempt, resp, error, deadline)
            if isinstance(outcome, HttpResponse):
                return outcome
            self._sleep(outcome)

    def _once(
        self,
        req: HttpRequest,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
        timeout: httpx.Timeout,
    ) -> HttpResponse:
        limit = self._core.settings.max_response_bytes
        with self._get_client().stream(
            req.method,
            url,
            headers=headers,
            content=body,
            params=dict(req.params) if req.params else None,
            timeout=timeout,
            follow_redirects=False,
        ) as response:
            chunks: list[bytes] = []
            size = 0
            for chunk in response.iter_bytes():
                size += len(chunk)
                if size > limit:
                    raise self._core.too_large(req)
                chunks.append(chunk)
            return self._core.to_response(response.status_code, response.headers, b"".join(chunks))

    def close(self) -> None:
        if self._owns_client and self._client is not None:
            self._client.close()
        self._closed = True


class AsyncTransport:
    """Drives flows with an ``httpx.AsyncClient``.

    The underlying client is bound to the event loop it was first used on; using the transport
    from another loop raises :class:`ConfigurationError` instead of failing obscurely.
    """

    def __init__(
        self,
        core: _Core,
        *,
        client: httpx.AsyncClient | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._core = core
        self._client = client
        self._owns_client = client is None
        self._sleep = sleep
        self._loop: asyncio.AbstractEventLoop | None = None
        self._closed = False

    @property
    def is_open(self) -> bool:
        return self._client is not None and self._owns_client and not self._closed

    def _get_client(self) -> httpx.AsyncClient:
        if self._closed:
            raise ConfigurationError("transport is closed", code="closed")
        loop = asyncio.get_running_loop()
        if self._loop is None:
            self._loop = loop
        elif self._loop is not loop:
            raise ConfigurationError(
                "this client is bound to another event loop; create one client per loop",
                code="event_loop_mismatch",
            )
        if self._client is None:
            self._client = httpx.AsyncClient(follow_redirects=False)
        return self._client

    async def run[T](self, flow: Flow[T]) -> T:
        deadline = self._core.monotonic() + self._core.settings.total_timeout
        try:
            req = next(flow)
        except StopIteration as stop:
            return stop.value  # type: ignore[no-any-return]
        while True:
            try:
                resp = await self.send(req, deadline)
            except ShippingError as exc:
                try:
                    req = flow.throw(exc)
                except StopIteration as stop:
                    return stop.value  # type: ignore[no-any-return]
                continue
            try:
                req = flow.send(resp)
            except StopIteration as stop:
                return stop.value  # type: ignore[no-any-return]

    async def send(self, req: HttpRequest, deadline: float) -> HttpResponse:
        core = self._core
        url, headers, body = core.build(req)
        attempt = 0
        while True:
            attempt += 1
            remaining = deadline - core.monotonic()
            if remaining <= 0:
                raise core.ambiguous(req, "deadline_exceeded")
            started = core.monotonic()
            resp: HttpResponse | None = None
            error: ShippingError | None = None
            try:
                async with asyncio.timeout(remaining):
                    resp = await self._once(req, url, headers, body, core.timeout(remaining))
                core.log(req, resp.status, attempt, started)
            except _NOT_SENT as exc:
                core.log(req, type(exc).__name__, attempt, started)
                error = core.not_sent(req, "connect_failed")
                error.__cause__ = exc  # safe: httpx errors carry no credentials
            except (httpx.TransportError, TimeoutError) as exc:
                core.log(req, type(exc).__name__, attempt, started)
                error = core.ambiguous(req, "transport_error")
                error.__cause__ = exc
            outcome = core.after_attempt(req, attempt, resp, error, deadline)
            if isinstance(outcome, HttpResponse):
                return outcome
            await self._sleep(outcome)

    async def _once(
        self,
        req: HttpRequest,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
        timeout: httpx.Timeout,
    ) -> HttpResponse:
        limit = self._core.settings.max_response_bytes
        async with self._get_client().stream(
            req.method,
            url,
            headers=headers,
            content=body,
            params=dict(req.params) if req.params else None,
            timeout=timeout,
            follow_redirects=False,
        ) as response:
            chunks: list[bytes] = []
            size = 0
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > limit:
                    raise self._core.too_large(req)
                chunks.append(chunk)
            return self._core.to_response(response.status_code, response.headers, b"".join(chunks))

    async def aclose(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
        self._closed = True


# ---------------------------------------------------------------------------------------------
# Explicit, allow-listed document download
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class FetchedDocument:
    media_type: str | None
    content: bytes = field(repr=False)


def _check_document_url(locator: DocumentLocator, allowed_hosts: frozenset[str]) -> str:
    parts = urlsplit(locator.url)
    if (
        parts.scheme != "https"
        or parts.hostname is None
        or parts.username is not None
        or parts.password is not None
        or parts.port not in (None, 443)
        or parts.hostname.lower() not in allowed_hosts
    ):
        raise InvalidRequest(
            "document URL is not on the adapter's allow-list", code="document_host_not_allowed"
        )
    return locator.url


def _document_from(response: httpx.Response, content: bytes) -> FetchedDocument:
    if response.status_code != 200:
        raise ProviderUnavailable("document download failed", code=f"http_{response.status_code}")
    return FetchedDocument(media_type=response.headers.get("content-type"), content=content)


def fetch_document(
    client: httpx.Client,
    locator: DocumentLocator,
    *,
    allowed_hosts: frozenset[str],
    max_bytes: int = 10_000_000,
    timeout: float = 30.0,
) -> FetchedDocument:
    """Download a document only from an explicitly allow-listed HTTPS host, without redirects."""
    url = _check_document_url(locator, allowed_hosts)
    with client.stream("GET", url, follow_redirects=False, timeout=timeout) as response:
        chunks, size = [], 0
        for chunk in response.iter_bytes():
            size += len(chunk)
            if size > max_bytes:
                raise ProviderProtocolError("document too large", code="document_too_large")
            chunks.append(chunk)
        return _document_from(response, b"".join(chunks))


async def afetch_document(
    client: httpx.AsyncClient,
    locator: DocumentLocator,
    *,
    allowed_hosts: frozenset[str],
    max_bytes: int = 10_000_000,
    timeout: float = 30.0,
) -> FetchedDocument:
    """Async variant of :func:`fetch_document`."""
    url = _check_document_url(locator, allowed_hosts)
    async with client.stream("GET", url, follow_redirects=False, timeout=timeout) as response:
        chunks, size = [], 0
        async for chunk in response.aiter_bytes():
            size += len(chunk)
            if size > max_bytes:
                raise ProviderProtocolError("document too large", code="document_too_large")
            chunks.append(chunk)
        return _document_from(response, b"".join(chunks))
