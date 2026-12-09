"""Prove that the default test run cannot reach external networks."""

from __future__ import annotations

import socket

import pytest
from pytest_socket import SocketBlockedError, SocketConnectBlockedError

from tests.conftest import require_optional

pytestmark = pytest.mark.unit


def test_external_connections_are_blocked() -> None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        with pytest.raises((SocketBlockedError, SocketConnectBlockedError)):
            sock.connect(("192.0.2.1", 443))  # TEST-NET-1, never routed
    finally:
        sock.close()


# Old httpcore releases leave the blocked socket for the GC to close (ResourceWarning).
@pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning")
def test_httpx_cannot_reach_the_internet() -> None:
    require_optional("httpx")
    import httpx

    with httpx.Client() as client, pytest.raises((SocketBlockedError, SocketConnectBlockedError)):
        client.get("https://192.0.2.1/v2/shipments")  # IP literal: no DNS lookup
