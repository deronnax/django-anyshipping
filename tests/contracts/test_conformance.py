"""Run the public conformance suite against every built-in backend, in sync and async modes."""

from __future__ import annotations

import pytest

from anyshipping import Registry
from anyshipping.testing.contracts import (
    ShippingBackendContract,
    ShippingHarness,
    TrackingBackendContract,
    TrackingHarness,
)
from tests.conftest import require_optional
from tests.contracts.harnesses import SHIPPING_HARNESSES, TRACKING_HARNESSES

pytestmark = pytest.mark.contract


def test_every_builtin_shipping_backend_has_a_harness() -> None:
    assert Registry("shipping").names() == set(SHIPPING_HARNESSES)


def test_every_builtin_tracking_backend_has_a_harness() -> None:
    assert Registry("tracking").names() == set(TRACKING_HARNESSES)


class TestShippingConformance(ShippingBackendContract):
    @pytest.fixture(params=sorted(SHIPPING_HARNESSES))
    def harness(self, request: pytest.FixtureRequest) -> ShippingHarness:
        if request.param != "fake":
            require_optional("httpx")
        return SHIPPING_HARNESSES[request.param]()


class TestTrackingConformance(TrackingBackendContract):
    @pytest.fixture(params=sorted(TRACKING_HARNESSES))
    def harness(self, request: pytest.FixtureRequest) -> TrackingHarness:
        if request.param != "fake":
            require_optional("httpx")
        return TRACKING_HARNESSES[request.param]()
