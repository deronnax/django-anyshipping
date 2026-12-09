"""DSN parsing and typed backend configuration.

DSN grammar (a *configuration identifier*, never an HTTP URL)::

    dsn     = scheme "://" account [ "?" query ]
    scheme  = [a-z][a-z0-9_-]{0,31}          ; case-insensitive, normalized to lowercase
    account = [A-Za-z0-9][A-Za-z0-9_.-]{0,63} ; case-sensitive alias of a configured account
    query   = "mode=" ( "test" | "live" )     ; case-sensitive value; default "test"

Rules:

* ASCII only, at most 256 characters, no whitespace or control characters.
* No percent-decoding is performed: any ``%`` is rejected.
* Rejected: userinfo (``user:pass@``), ports, paths (including a trailing ``/``), ``;params``,
  fragments (``#``), empty query values, unknown query keys and duplicated keys.
* Credentials never appear in a DSN; they come from typed settings (``OPTIONS``) or an injected
  secret resolver.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from types import MappingProxyType
from typing import Any, ClassVar, get_args

from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

from anyshipping.enums import Environment
from anyshipping.errors import ConfigurationError

__all__ = [
    "DSN",
    "BackendConfig",
    "BackendSettings",
    "HttpSettings",
    "SecretResolver",
    "parse_dsn",
    "validate_settings",
]

_SCHEME = re.compile(r"[a-z][a-z0-9_-]{0,31}")
_ACCOUNT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_ALLOWED_QUERY_KEYS = frozenset({"mode"})
_MAX_DSN_LENGTH = 256

#: ``resolver(scheme, account, setting_name) -> secret or None``
SecretResolver = Callable[[str, str, str], str | None]


@dataclass(frozen=True, slots=True)
class DSN:
    scheme: str
    account: str
    mode: Environment = Environment.TEST

    def __str__(self) -> str:
        return f"{self.scheme}://{self.account}?mode={self.mode.value}"


def parse_dsn(value: object) -> DSN:
    """Parse and strictly validate a DSN. Raises :class:`ConfigurationError`.

    Error messages never echo the DSN itself (it may have been mis-pasted with a secret).
    """
    if not isinstance(value, str):
        raise ConfigurationError("DSN must be a string", code="dsn_type")
    if len(value) > _MAX_DSN_LENGTH:
        raise ConfigurationError("DSN is too long", code="dsn_too_long")
    if not value.isascii() or any(c.isspace() or ord(c) < 0x20 or ord(c) == 0x7F for c in value):
        raise ConfigurationError(
            "DSN must be ASCII without whitespace or control characters", code="dsn_charset"
        )
    for forbidden, code in (("%", "dsn_percent"), ("#", "dsn_fragment"), (";", "dsn_params")):
        if forbidden in value:
            raise ConfigurationError(f"DSN must not contain {forbidden!r}", code=code)

    scheme_part, sep, rest = value.partition("://")
    if not sep:
        raise ConfigurationError("DSN must look like 'provider://account'", code="dsn_format")
    scheme = scheme_part.lower()
    if not _SCHEME.fullmatch(scheme):
        raise ConfigurationError("invalid DSN scheme", code="dsn_scheme")

    authority, qsep, query = rest.partition("?")
    if "@" in authority:
        raise ConfigurationError(
            "credentials must not be embedded in a DSN; use OPTIONS or a secret resolver",
            code="dsn_userinfo",
        )
    if "/" in authority:
        raise ConfigurationError("DSN must not contain a path", code="dsn_path")
    if ":" in authority:
        raise ConfigurationError("DSN must not contain a port or host override", code="dsn_port")
    if not _ACCOUNT.fullmatch(authority):
        raise ConfigurationError("invalid DSN account alias", code="dsn_account")

    mode = Environment.TEST
    if qsep:
        if not query:
            raise ConfigurationError("empty DSN query", code="dsn_query_empty")
        seen: set[str] = set()
        for piece in query.split("&"):
            key, eq, val = piece.partition("=")
            if not eq or not key or not val:
                raise ConfigurationError("malformed DSN query parameter", code="dsn_query")
            if key not in _ALLOWED_QUERY_KEYS:
                raise ConfigurationError("unknown DSN query parameter", code="dsn_query_key")
            if key in seen:
                raise ConfigurationError("duplicate DSN query parameter", code="dsn_query_dup")
            seen.add(key)
            try:
                mode = Environment(val)
            except ValueError:
                raise ConfigurationError(
                    "DSN mode must be 'test' or 'live'", code="dsn_mode"
                ) from None
    return DSN(scheme=scheme, account=authority, mode=mode)


class BackendSettings(BaseModel):
    """Base class for typed backend settings (``OPTIONS``). Unknown keys are rejected."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    #: Settings keys a host may not provide because they would override security decisions.
    reserved_keys: ClassVar[frozenset[str]] = frozenset({"base_url", "host", "url", "mode"})


class HttpSettings(BackendSettings):
    """Common settings for HTTP adapters. The provider base URL is fixed by the adapter."""

    connect_timeout: float = Field(default=5.0, gt=0, le=60)
    read_timeout: float = Field(default=30.0, gt=0, le=300)
    write_timeout: float = Field(default=30.0, gt=0, le=300)
    pool_timeout: float = Field(default=5.0, gt=0, le=60)
    total_timeout: float = Field(default=60.0, gt=0, le=600)
    """Upper bound for a whole operation, including safe read retries."""
    max_read_attempts: int = Field(default=3, ge=1, le=5)
    """Attempts for documented safe reads only. Mutations are attempted exactly once."""
    max_response_bytes: int = Field(default=5_000_000, gt=0, le=50_000_000)


@dataclass(frozen=True, slots=True)
class BackendConfig:
    """Resolved configuration for one backend instance."""

    dsn: DSN
    options: Mapping[str, Any] = field(default_factory=dict, repr=False)
    allow_live: bool = False
    quote_max_age: timedelta | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "options", MappingProxyType(dict(self.options)))
        if self.dsn.mode is Environment.LIVE and not self.allow_live:
            raise ConfigurationError(
                "live mode requires explicit host authorization (allow_live=True)",
                code="live_not_authorized",
                provider=self.dsn.scheme,
            )
        if "mode" in self.options and self.options["mode"] != self.dsn.mode.value:
            raise ConfigurationError(
                "OPTIONS 'mode' conflicts with the DSN mode", code="mode_conflict"
            )


def _is_secret_field(annotation: object) -> bool:
    return annotation is SecretStr or SecretStr in get_args(annotation)


def validate_settings[S: BackendSettings](
    settings_cls: type[S],
    config: BackendConfig,
    *,
    secret_resolver: SecretResolver | None = None,
) -> S:
    """Validate ``OPTIONS`` against the backend's settings schema.

    Validation errors are re-raised as :class:`ConfigurationError` listing only field names and
    error types, never the offending values.
    """
    options = {k: v for k, v in config.options.items() if k != "mode"}
    reserved = settings_cls.reserved_keys & options.keys()
    if reserved:
        raise ConfigurationError(
            "reserved option(s) not allowed: " + ", ".join(sorted(reserved)),
            code="reserved_option",
            provider=config.dsn.scheme,
        )
    if secret_resolver is not None:
        for name, info in settings_cls.model_fields.items():
            if name not in options and _is_secret_field(info.annotation):
                secret = secret_resolver(config.dsn.scheme, config.dsn.account, name)
                if secret is not None:
                    options[name] = secret
    try:
        return settings_cls.model_validate(options)
    except ValidationError as exc:
        details = ", ".join(
            f"{'.'.join(str(p) for p in err['loc']) or '<root>'}: {err['type']}"
            for err in exc.errors(include_input=False, include_url=False)
        )
        raise ConfigurationError(
            f"invalid OPTIONS ({details})", code="invalid_options", provider=config.dsn.scheme
        ) from None
