"""Machinery shared by shipping and tracking backends (lifecycle, identity, HTTP driving)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from types import TracebackType
from typing import TYPE_CHECKING, ClassVar, Self

from anyshipping.capabilities import AsyncSupport, Capabilities
from anyshipping.config import BackendConfig, BackendSettings, HttpSettings
from anyshipping.enums import Environment
from anyshipping.errors import ConfigurationError

if TYPE_CHECKING:
    import httpx

    from anyshipping.transport import AsyncTransport, Flow, SyncTransport, _Core

__all__ = ["Backend", "BackendIdentity", "Clock", "HttpMixin", "utc_now"]

type Clock = Callable[[], datetime]


def utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True, slots=True)
class BackendIdentity:
    provider: str
    account: str
    environment: Environment


class Backend:
    """Common base: identity, settings, clock, and sync/async resource lifecycle."""

    #: Registered backend name (equals the DSN scheme and ``ProviderRef.provider``).
    name: ClassVar[str]
    capabilities: ClassVar[Capabilities] = Capabilities()
    async_support: ClassVar[AsyncSupport] = AsyncSupport.NATIVE
    Settings: ClassVar[type[BackendSettings]] = BackendSettings
    supported_environments: ClassVar[frozenset[Environment]] = frozenset(Environment)
    #: True for adapters only validated against fixtures (never against a live API).
    experimental: ClassVar[bool] = False

    def __init__(
        self,
        *,
        config: BackendConfig,
        settings: BackendSettings,
        http_client: httpx.Client | None = None,
        async_http_client: httpx.AsyncClient | None = None,
        clock: Clock | None = None,
    ) -> None:
        if config.dsn.mode not in self.supported_environments:
            raise ConfigurationError(
                f"environment '{config.dsn.mode.value}' is not available for this provider",
                code="environment_unsupported",
                provider=config.dsn.scheme,
            )
        if not isinstance(settings, self.Settings):
            raise ConfigurationError("settings type does not match backend", code="settings_type")
        self.config = config
        self.settings = settings
        self.identity = BackendIdentity(
            provider=config.dsn.scheme, account=config.dsn.account, environment=config.dsn.mode
        )
        self.clock: Clock = clock or utc_now
        self._http_client = http_client
        self._async_http_client = async_http_client
        self.setup()

    def setup(self) -> None:
        """Hook for subclasses to initialize state after construction."""

    # -- lifecycle -----------------------------------------------------------------------------

    def close(self) -> None:
        """Release owned sync resources. Injected clients are left open."""

    async def aclose(self) -> None:
        """Release owned sync and async resources. Injected clients are left open."""
        self.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    def __repr__(self) -> str:
        i = self.identity
        return f"<{type(self).__name__} {i.provider}://{i.account} ({i.environment.value})>"


class HttpMixin(Backend):
    """Lazily creates sync/async transports for adapters written as sans-I/O flows."""

    async_support: ClassVar[AsyncSupport] = AsyncSupport.NATIVE
    Settings: ClassVar[type[BackendSettings]] = HttpSettings
    #: Fixed provider base URL. Never configurable from settings or the DSN.
    base_url: ClassVar[str]
    request_id_header: ClassVar[str | None] = None

    _sync: SyncTransport | None = None
    _async: AsyncTransport | None = None

    def auth_headers(self) -> Mapping[str, str]:
        """Authentication headers (built on demand, never stored in reprs or logs)."""
        raise NotImplementedError

    def extra_headers(self) -> Mapping[str, str]:
        return {}

    @property
    def http_settings(self) -> HttpSettings:
        if not isinstance(self.settings, HttpSettings):  # pragma: no cover - guarded in __init__
            raise ConfigurationError("HTTP backend requires HttpSettings", code="settings_type")
        return self.settings

    def _core(self) -> _Core:
        from anyshipping.transport import _Core

        return _Core(
            provider=self.identity.provider,
            base_url=self.base_url,
            auth_headers=self.auth_headers,
            settings=self.http_settings,
            request_id_header=self.request_id_header,
            extra_headers=self.extra_headers(),
        )

    def _sync_transport(self) -> SyncTransport:
        if self._sync is None:
            from anyshipping.transport import SyncTransport

            self._sync = SyncTransport(self._core(), client=self._http_client)
        return self._sync

    def _async_transport(self) -> AsyncTransport:
        if self._async is None:
            from anyshipping.transport import AsyncTransport

            self._async = AsyncTransport(self._core(), client=self._async_http_client)
        return self._async

    def _run[T](self, flow: Flow[T]) -> T:
        return self._sync_transport().run(flow)

    async def _arun[T](self, flow: Flow[T]) -> T:
        return await self._async_transport().run(flow)

    def close(self) -> None:
        if self._sync is not None:
            self._sync.close()
        if self._async is not None and self._async.is_open:
            raise ConfigurationError(
                "an owned async HTTP client is still open; use 'aclose()' / 'async with'",
                code="async_resource_open",
            )

    async def aclose(self) -> None:
        if self._sync is not None:
            self._sync.close()
        if self._async is not None:
            await self._async.aclose()


async def run_in_thread[T](func: Callable[[], T]) -> T:
    """Thread-based compatibility wrapper (see :class:`AsyncSupport.THREAD_WRAPPER`)."""
    return await asyncio.to_thread(func)
