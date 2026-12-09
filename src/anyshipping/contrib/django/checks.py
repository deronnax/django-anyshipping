"""Django system checks: validate settings shape, DSNs and backend names.

No network access, no backend import, and no secret or OPTIONS value is ever echoed.
"""

from __future__ import annotations

from typing import Any

from django.conf import settings
from django.core.checks import CheckMessage, Error, register

from anyshipping.config import parse_dsn
from anyshipping.contrib.django.connections import (
    ENTRY_KEYS,
    SETTING_NAMES,
    Kind,
    registry_for,
)
from anyshipping.enums import Environment
from anyshipping.errors import ConfigurationError

__all__ = ["check_backends"]


@register("anyshipping")
def check_backends(app_configs: Any = None, **kwargs: Any) -> list[CheckMessage]:
    errors: list[CheckMessage] = []
    kind: Kind
    for kind in ("shipping", "tracking"):
        name = SETTING_NAMES[kind]
        backends = getattr(settings, name, None)
        if backends is None:
            continue
        if not isinstance(backends, dict):
            errors.append(Error(f"settings.{name} must be a dict.", id="anyshipping.E001"))
            continue
        try:
            available = registry_for(kind).names()
        except ConfigurationError as exc:
            errors.append(Error(f"{kind} backend registry: {exc.message}", id="anyshipping.E005"))
            continue
        for alias, entry in backends.items():
            where = f"settings.{name}[{alias!r}]"
            if not isinstance(entry, dict) or not isinstance(entry.get("DSN"), str):
                errors.append(
                    Error(f"{where} must be a dict with a 'DSN' string.", id="anyshipping.E002")
                )
                continue
            unknown = sorted(set(entry) - ENTRY_KEYS)
            if unknown:
                errors.append(
                    Error(
                        f"{where} has unknown key(s): {', '.join(unknown)}.", id="anyshipping.E002"
                    )
                )
            if "OPTIONS" in entry and not isinstance(entry["OPTIONS"], dict):
                errors.append(Error(f"{where}['OPTIONS'] must be a dict.", id="anyshipping.E006"))
            if not isinstance(entry.get("ALLOW_LIVE", False), bool):
                errors.append(
                    Error(f"{where}['ALLOW_LIVE'] must be a bool.", id="anyshipping.E007")
                )
            try:
                dsn = parse_dsn(entry["DSN"])
            except ConfigurationError as exc:
                errors.append(
                    Error(f"{where}['DSN'] is invalid: {exc.message}.", id="anyshipping.E003")
                )
                continue
            if dsn.scheme not in available:
                errors.append(
                    Error(
                        f"{where}: unknown or disallowed {kind} backend '{dsn.scheme}'.",
                        id="anyshipping.E004",
                    )
                )
            if dsn.mode is Environment.LIVE and entry.get("ALLOW_LIVE") is not True:
                errors.append(
                    Error(f"{where}: live mode requires 'ALLOW_LIVE': True.", id="anyshipping.E008")
                )
    return errors
