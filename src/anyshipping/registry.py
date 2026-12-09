"""Backend registry based on standard entry points.

Groups: ``anyshipping.shipping_backends`` and ``anyshipping.tracking_backends``. Built-in backends
are declared as entry points by the ``anyshipping`` distribution itself; their names are reserved
and may only be provided by that distribution. Duplicate names are rejected. Nothing is ever
imported from a dotted path supplied by configuration or user input.

Installed plugins execute Python code: treat them as trusted dependencies.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from importlib.metadata import EntryPoint, entry_points
from typing import Literal

from anyshipping._backend import Backend
from anyshipping.errors import ConfigurationError

__all__ = [
    "BUILTIN_SHIPPING",
    "BUILTIN_TRACKING",
    "SHIPPING_GROUP",
    "TRACKING_GROUP",
    "Registry",
]

SHIPPING_GROUP = "anyshipping.shipping_backends"
TRACKING_GROUP = "anyshipping.tracking_backends"
BUILTIN_SHIPPING = frozenset({"fake", "easypost", "shippo"})
BUILTIN_TRACKING = frozenset({"fake", "ship24"})
_DISTRIBUTION = "anyshipping"

Kind = Literal["shipping", "tracking"]


def _dist_name(ep: EntryPoint) -> str | None:
    dist = ep.dist
    if dist is None:
        return None
    name = dist.metadata["Name"] if dist.metadata else None
    return name.lower().replace("_", "-") if isinstance(name, str) else None


class Registry:
    """Resolves backend names to backend classes for one kind (shipping or tracking).

    :param allowed: optional allowlist of backend names; others are rejected.
    :param extra: explicitly registered classes (e.g. test doubles), checked for conflicts.
    :param discover: discover installed entry points (default True).
    """

    def __init__(
        self,
        kind: Kind,
        *,
        allowed: Collection[str] | None = None,
        extra: Mapping[str, type[Backend]] | None = None,
        discover: bool = True,
        _entry_points: Iterable[EntryPoint] | None = None,
    ) -> None:
        self.kind = kind
        self.group = SHIPPING_GROUP if kind == "shipping" else TRACKING_GROUP
        self._builtins = BUILTIN_SHIPPING if kind == "shipping" else BUILTIN_TRACKING
        self._allowed = frozenset(allowed) if allowed is not None else None
        self._extra = dict(extra or {})
        self._discover = discover
        self._injected_eps = list(_entry_points) if _entry_points is not None else None
        self._eps: dict[str, EntryPoint] | None = None

    def _entry_points(self) -> dict[str, EntryPoint]:
        if self._eps is None:
            found: dict[str, EntryPoint] = {}
            if self._discover:
                eps = (
                    self._injected_eps
                    if self._injected_eps is not None
                    else list(entry_points(group=self.group))
                )
                for ep in eps:
                    if ep.name in found:
                        raise ConfigurationError(
                            f"duplicate {self.kind} backend name '{ep.name}'",
                            code="duplicate_backend",
                        )
                    if ep.name in self._builtins and _dist_name(ep) != _DISTRIBUTION:
                        raise ConfigurationError(
                            f"backend name '{ep.name}' is reserved for a built-in backend",
                            code="reserved_backend_name",
                        )
                    found[ep.name] = ep
            for name in self._extra:
                if name in found:
                    raise ConfigurationError(
                        f"duplicate {self.kind} backend name '{name}'", code="duplicate_backend"
                    )
            self._eps = found
        return self._eps

    def names(self) -> frozenset[str]:
        """Available backend names, without importing any backend module."""
        names = set(self._entry_points()) | set(self._extra)
        if self._allowed is not None:
            names &= self._allowed
        return frozenset(names)

    def load(self, name: str) -> type[Backend]:
        """Import and return the backend class registered under ``name``."""
        if self._allowed is not None and name not in self._allowed:
            raise ConfigurationError(
                f"{self.kind} backend '{name}' is not in the allowlist", code="backend_not_allowed"
            )
        eps = self._entry_points()
        if name in self._extra:
            obj: object = self._extra[name]
        elif name in eps:
            obj = eps[name].load()
        else:
            raise ConfigurationError(
                f"unknown {self.kind} backend '{name}'", code="unknown_backend"
            )
        return self._check_kind(name, obj)

    def _check_kind(self, name: str, obj: object) -> type[Backend]:
        from anyshipping.backends.base import ShippingBackend
        from anyshipping.tracking.base import TrackingBackend

        expected: type[Backend] = ShippingBackend if self.kind == "shipping" else TrackingBackend
        if not isinstance(obj, type) or not issubclass(obj, expected):
            raise ConfigurationError(
                f"'{name}' is not a {self.kind} backend class", code="invalid_backend_kind"
            )
        if getattr(obj, "name", None) != name:
            raise ConfigurationError(
                f"backend class registered as '{name}' declares a different name",
                code="backend_name_mismatch",
            )
        return obj
