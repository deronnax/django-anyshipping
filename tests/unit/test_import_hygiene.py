from __future__ import annotations

import subprocess
import sys

import pytest

pytestmark = pytest.mark.unit


def _run(code: str) -> None:
    subprocess.run([sys.executable, "-I", "-c", code], check=True, timeout=60)  # noqa: S603


def test_core_import_has_no_framework_or_http_side_effects() -> None:
    _run(
        "import sys, anyshipping, anyshipping.testing.data\n"
        "bad = [m for m in ('django', 'httpx', 'anyshipping.backends.easypost',"
        " 'anyshipping.tracking.ship24', 'anyshipping.contrib') if m in sys.modules]\n"
        "assert not bad, bad\n"
    )


def test_fake_end_to_end_without_optional_dependencies() -> None:
    _run(
        "import sys\n"
        "from anyshipping import ShippingClient, select_quote\n"
        "from anyshipping.testing.data import domestic_request\n"
        "req = domestic_request()\n"
        "with ShippingClient.from_dsn('fake://default') as c:\n"
        "    q = select_quote(c.quote(req), service='FAKE-ECONOMY')\n"
        "    assert c.purchase(req, q, idempotency_key='intent-0001').status == 'purchased'\n"
        "assert 'httpx' not in sys.modules and 'django' not in sys.modules\n"
    )
