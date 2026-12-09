from __future__ import annotations

import contextlib
import string

import pytest
from hypothesis import given
from hypothesis import strategies as st

from anyshipping import DSN, ConfigurationError, Environment, parse_dsn
from anyshipping.config import BackendConfig

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("fake://default", DSN("fake", "default", Environment.TEST)),
        ("easypost://warehouse?mode=test", DSN("easypost", "warehouse", Environment.TEST)),
        (
            "EasyPost://Warehouse-2.eu?mode=live",
            DSN("easypost", "Warehouse-2.eu", Environment.LIVE),
        ),
        ("ship24://observability", DSN("ship24", "observability", Environment.TEST)),
    ],
)
def test_valid(value: str, expected: DSN) -> None:
    assert parse_dsn(value) == expected


@pytest.mark.parametrize(
    ("value", "code"),
    [
        (123, "dsn_type"),
        ("fake:/default", "dsn_format"),
        ("fake://user:secret@default", "dsn_userinfo"),
        ("fake://key@default", "dsn_userinfo"),
        ("fake://default/path", "dsn_path"),
        ("fake://default/", "dsn_path"),
        ("fake://default:8080", "dsn_port"),
        ("fake://api.example.com:443", "dsn_port"),
        ("fake://default#frag", "dsn_fragment"),
        ("fake://default;p=1", "dsn_params"),
        ("fake://de%66ault", "dsn_percent"),
        ("fake://default?", "dsn_query_empty"),
        ("fake://default?mode", "dsn_query"),
        ("fake://default?mode=", "dsn_query"),
        ("fake://default?mode=test&mode=test", "dsn_query_dup"),
        ("fake://default?host=evil.example", "dsn_query_key"),
        ("fake://default?base_url=x", "dsn_query_key"),
        ("fake://default?mode=LIVE", "dsn_mode"),
        ("fake://default?mode=prod", "dsn_mode"),
        ("fake://", "dsn_account"),
        ("fake://-bad", "dsn_account"),
        ("1fake://default", "dsn_scheme"),
        ("fa ke://default", "dsn_charset"),
        ("fake://défaut", "dsn_charset"),
        ("fake://" + "a" * 300, "dsn_too_long"),
    ],
)
def test_invalid(value: object, code: str) -> None:
    with pytest.raises(ConfigurationError) as info:
        parse_dsn(value)
    assert info.value.code == code


def test_error_never_echoes_the_dsn() -> None:
    with pytest.raises(ConfigurationError) as info:
        parse_dsn("easypost://EZAKsecretvalue@warehouse")
    assert "EZAKsecretvalue" not in str(info.value)
    assert "EZAKsecretvalue" not in repr(info.value)


def test_live_requires_explicit_authorization() -> None:
    with pytest.raises(ConfigurationError) as info:
        BackendConfig(dsn=parse_dsn("fake://default?mode=live"))
    assert info.value.code == "live_not_authorized"
    assert BackendConfig(dsn=parse_dsn("fake://default?mode=live"), allow_live=True)


def test_conflicting_mode_option_fails_closed() -> None:
    with pytest.raises(ConfigurationError) as info:
        BackendConfig(
            dsn=parse_dsn("fake://default?mode=test"), options={"mode": "live"}, allow_live=True
        )
    assert info.value.code == "mode_conflict"


def test_options_are_hidden_from_repr() -> None:
    config = BackendConfig(dsn=parse_dsn("fake://default"), options={"api_key": "s3cr3t"})
    assert "s3cr3t" not in repr(config)


_alias = st.text(alphabet=string.ascii_letters + string.digits + "_.-", min_size=0, max_size=63)


@given(
    first=st.sampled_from(string.ascii_letters + string.digits),
    rest=_alias,
    mode=st.sampled_from([None, "test", "live"]),
)
def test_roundtrip_valid_dsns(first: str, rest: str, mode: str | None) -> None:
    account = first + rest
    value = f"fake://{account}" + (f"?mode={mode}" if mode else "")
    dsn = parse_dsn(value)
    assert dsn.account == account
    assert parse_dsn(str(dsn)) == dsn


@given(st.text(max_size=300))
def test_arbitrary_input_never_crashes(value: str) -> None:
    with contextlib.suppress(ConfigurationError):
        parse_dsn(value)
