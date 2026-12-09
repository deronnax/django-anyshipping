"""Smoke test for an *installed* distribution (run outside the source checkout).

Usage: python smoke.py [--extras]
"""

from __future__ import annotations

import sys
from importlib.metadata import entry_points, files, version
from pathlib import Path


def main() -> None:
    import anyshipping

    location = Path(anyshipping.__file__).resolve()
    assert "site-packages" in location.parts or "dist-packages" in location.parts, location
    assert version("anyshipping") == anyshipping.__version__
    assert any(str(f).endswith("anyshipping/py.typed") for f in files("anyshipping") or [])
    shipping = {ep.name for ep in entry_points(group="anyshipping.shipping_backends")}
    tracking = {ep.name for ep in entry_points(group="anyshipping.tracking_backends")}
    assert {"fake", "easypost", "shippo"} <= shipping, shipping
    assert {"fake", "ship24"} <= tracking, tracking

    from anyshipping import ShippingClient, select_quote
    from anyshipping.testing.data import domestic_request

    request = domestic_request()
    with ShippingClient.from_dsn("fake://default") as client:
        quote = select_quote(client.quote(request), service="FAKE-ECONOMY")
        purchase = client.purchase(request, quote, idempotency_key="smoke-0001")
        assert purchase.status == "purchased"
    assert "httpx" not in sys.modules and "django" not in sys.modules

    if "--extras" in sys.argv:
        import anyshipping.backends.easypost
        import anyshipping.contrib.django
        import anyshipping.tracking.ship24

        client = ShippingClient.from_dsn("easypost://smoke", options={"api_key": "not-used"})
        client.close()
    print("smoke test ok:", version("anyshipping"), "extras" if "--extras" in sys.argv else "core")


if __name__ == "__main__":
    main()
