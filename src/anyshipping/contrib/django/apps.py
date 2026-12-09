from __future__ import annotations

from django.apps import AppConfig


class AnyshippingConfig(AppConfig):
    name = "anyshipping.contrib.django"
    label = "anyshipping"
    verbose_name = "anyshipping"

    def ready(self) -> None:
        # Only registers system checks: no network, no client construction, no settings I/O.
        from anyshipping.contrib.django import checks  # noqa: F401
