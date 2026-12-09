from __future__ import annotations

from importlib.metadata import EntryPoint
from typing import ClassVar

import pytest

from anyshipping import ConfigurationError, Registry, ShippingClient
from anyshipping.backends.fake import FakeShippingBackend
from anyshipping.tracking.fake import FakeTrackingBackend

pytestmark = pytest.mark.unit


def test_builtin_names_without_import() -> None:
    assert {"fake", "easypost", "shippo"} <= Registry("shipping").names()
    assert {"fake", "ship24"} <= Registry("tracking").names()


def test_allowlist() -> None:
    reg = Registry("shipping", allowed=["fake"])
    assert reg.names() == {"fake"}
    with pytest.raises(ConfigurationError) as info:
        reg.load("easypost")
    assert info.value.code == "backend_not_allowed"


def test_unknown_backend() -> None:
    with pytest.raises(ConfigurationError) as info:
        Registry("shipping").load("nope")
    assert info.value.code == "unknown_backend"


def _ep(name: str, value: str) -> EntryPoint:
    return EntryPoint(name=name, value=value, group="anyshipping.shipping_backends")


def test_duplicate_plugin_names_rejected() -> None:
    eps = [_ep("acme", "a:B"), _ep("acme", "c:D")]
    with pytest.raises(ConfigurationError) as info:
        Registry("shipping", _entry_points=eps).names()
    assert info.value.code == "duplicate_backend"


def test_builtin_name_cannot_be_hijacked() -> None:
    eps = [_ep("easypost", "evil.module:Backend")]  # no distribution -> not anyshipping
    with pytest.raises(ConfigurationError) as info:
        Registry("shipping", _entry_points=eps).names()
    assert info.value.code == "reserved_backend_name"


def test_invalid_plugin_kind() -> None:
    reg = Registry("shipping", extra={"tracky": FakeTrackingBackend})  # type: ignore[dict-item]
    with pytest.raises(ConfigurationError) as info:
        reg.load("tracky")
    assert info.value.code == "invalid_backend_kind"
    reg = Registry("shipping", _entry_points=[_ep("notaclass", "builtins:len")])
    with pytest.raises(ConfigurationError):
        reg.load("notaclass")


def test_name_mismatch_and_extra_conflict() -> None:
    class Renamed(FakeShippingBackend):
        name: ClassVar[str] = "other"

    with pytest.raises(ConfigurationError) as info:
        Registry("shipping", extra={"acme": Renamed}).load("acme")
    assert info.value.code == "backend_name_mismatch"
    with pytest.raises(ConfigurationError):
        Registry("shipping", extra={"fake": FakeShippingBackend}).names()


def test_no_arbitrary_import_from_configuration() -> None:
    with pytest.raises(ConfigurationError):
        ShippingClient.from_dsn("os://path")
    with pytest.raises(ConfigurationError):
        Registry("shipping").load("anyshipping.backends.fake:FakeShippingBackend")


def test_registry_kind_mismatch() -> None:
    with pytest.raises(ConfigurationError):
        ShippingClient.from_dsn("fake://default", registry=Registry("tracking"))


def test_third_party_plugin_by_extra() -> None:
    class AcmeBackend(FakeShippingBackend):
        name: ClassVar[str] = "acme"

    client = ShippingClient.from_dsn(
        "acme://main", registry=Registry("shipping", extra={"acme": AcmeBackend})
    )
    assert client.identity.provider == "acme"
