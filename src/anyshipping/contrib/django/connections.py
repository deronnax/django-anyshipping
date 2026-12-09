"""Settings lookup and client construction.

Settings are read on every call (no module-level cache), so ``override_settings`` works and no
client is shared between threads or requests. Each returned client owns its HTTP resources: use
it as a (async) context manager.

Settings::

    SHIPPING_BACKENDS = {
        "default": {"DSN": "fake://default"},
        "sandbox": {
            "DSN": "easypost://warehouse?mode=test",
            "OPTIONS": {"api_key": "..."},       # validated by the backend's settings schema
            "ALLOW_LIVE": False,                 # required True for ?mode=live
            "QUOTE_MAX_AGE_SECONDS": 900,        # optional local quote age limit
        },
    }
    TRACKING_BACKENDS = {"default": {"DSN": "fake://default"}}
    ANYSHIPPING_SHIPPING_ALLOWLIST = ["fake", "easypost"]   # optional
    ANYSHIPPING_TRACKING_ALLOWLIST = ["fake", "ship24"]     # optional
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Literal

from django.conf import settings

from anyshipping.client import ShippingClient, TrackingClient
from anyshipping.errors import ConfigurationError
from anyshipping.registry import Registry

__all__ = [
    "ENTRY_KEYS",
    "BackendEntry",
    "get_backend_config",
    "get_shipping_client",
    "get_tracking_client",
    "registry_for",
]

Kind = Literal["shipping", "tracking"]
SETTING_NAMES: Mapping[Kind, str] = {
    "shipping": "SHIPPING_BACKENDS",
    "tracking": "TRACKING_BACKENDS",
}
ALLOWLIST_NAMES: Mapping[Kind, str] = {
    "shipping": "ANYSHIPPING_SHIPPING_ALLOWLIST",
    "tracking": "ANYSHIPPING_TRACKING_ALLOWLIST",
}
ENTRY_KEYS = frozenset({"DSN", "OPTIONS", "ALLOW_LIVE", "QUOTE_MAX_AGE_SECONDS"})


@dataclass(frozen=True)
class BackendEntry:
    dsn: str
    options: Mapping[str, Any]
    allow_live: bool
    quote_max_age: timedelta | None


def registry_for(kind: Kind) -> Registry:
    allowed = getattr(settings, ALLOWLIST_NAMES[kind], None)
    return Registry(kind, allowed=allowed)


def get_backend_config(kind: Kind, alias: str = "default") -> BackendEntry:
    name = SETTING_NAMES[kind]
    backends = getattr(settings, name, None)
    if not isinstance(backends, Mapping):
        raise ConfigurationError(f"settings.{name} must be a dict", code="django_settings")
    entry = backends.get(alias)
    if not isinstance(entry, Mapping):
        raise ConfigurationError(f"unknown {kind} backend alias '{alias}'", code="unknown_alias")
    unknown = set(entry) - ENTRY_KEYS
    if unknown:
        raise ConfigurationError(
            f"unknown key(s) in settings.{name}['{alias}']: {', '.join(sorted(unknown))}",
            code="django_settings",
        )
    options = entry.get("OPTIONS", {})
    allow_live = entry.get("ALLOW_LIVE", False)
    max_age = entry.get("QUOTE_MAX_AGE_SECONDS")
    if not isinstance(entry.get("DSN"), str):
        raise ConfigurationError(
            f"settings.{name}['{alias}']['DSN'] must be a string", code="django_settings"
        )
    if not isinstance(options, Mapping):
        raise ConfigurationError(
            f"settings.{name}['{alias}']['OPTIONS'] must be a dict", code="django_settings"
        )
    if not isinstance(allow_live, bool):
        raise ConfigurationError(
            f"settings.{name}['{alias}']['ALLOW_LIVE'] must be a bool", code="django_settings"
        )
    if max_age is not None and (not isinstance(max_age, int) or max_age <= 0):
        raise ConfigurationError(
            f"settings.{name}['{alias}']['QUOTE_MAX_AGE_SECONDS'] must be a positive int",
            code="django_settings",
        )
    return BackendEntry(
        dsn=entry["DSN"],
        options=options,
        allow_live=allow_live,
        quote_max_age=timedelta(seconds=max_age) if max_age else None,
    )


def get_shipping_client(alias: str = "default", **kwargs: Any) -> ShippingClient:
    """Build a new :class:`ShippingClient` for ``alias``. Extra kwargs (``http_client``,
    ``async_http_client``, ``clock``, ``secret_resolver``) are passed through."""
    entry = get_backend_config("shipping", alias)
    return ShippingClient.from_dsn(
        entry.dsn,
        options=entry.options,
        allow_live=entry.allow_live,
        quote_max_age=entry.quote_max_age,
        registry=registry_for("shipping"),
        **kwargs,
    )


def get_tracking_client(alias: str = "default", **kwargs: Any) -> TrackingClient:
    """Build a new :class:`TrackingClient` for ``alias``."""
    entry = get_backend_config("tracking", alias)
    return TrackingClient.from_dsn(
        entry.dsn,
        options=entry.options,
        allow_live=entry.allow_live,
        registry=registry_for("tracking"),
        **kwargs,
    )
