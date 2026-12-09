"""Thin, optional Django integration (Django 5.2 LTS and later).

Add ``"anyshipping.contrib.django"`` to ``INSTALLED_APPS`` to enable system checks, configure
``SHIPPING_BACKENDS`` / ``TRACKING_BACKENDS``, and use :func:`get_shipping_client` /
:func:`get_tracking_client`. Django Tasks helpers (Django >= 6.0) live in
:mod:`anyshipping.contrib.django.tasks`.
"""

from anyshipping.contrib.django.connections import (
    get_backend_config,
    get_shipping_client,
    get_tracking_client,
)

__all__ = ["get_backend_config", "get_shipping_client", "get_tracking_client"]
