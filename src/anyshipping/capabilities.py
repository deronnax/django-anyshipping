"""Static capabilities: what an adapter *implements*, not what a shipment is eligible for."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from enum import StrEnum
from types import MappingProxyType

from anyshipping.enums import Knowledge, Operation

__all__ = ["AsyncSupport", "Capabilities"]


class AsyncSupport(StrEnum):
    """How a backend provides its ``a*`` methods."""

    NATIVE = "native"
    """Non-blocking implementation (e.g. ``httpx.AsyncClient``, or pure in-memory logic)."""
    THREAD_WRAPPER = "thread_wrapper"
    """Compatibility wrapper running the sync implementation in a worker thread
    (:func:`asyncio.to_thread`). Cancellation cannot interrupt the underlying call."""


class Capabilities(Mapping[Operation, Knowledge]):
    """Immutable ``Operation -> Knowledge`` mapping. Missing operations are ``UNKNOWN``."""

    __slots__ = ("_data",)

    def __init__(self, data: Mapping[Operation, Knowledge] | None = None, /) -> None:
        self._data: Mapping[Operation, Knowledge] = MappingProxyType(dict(data or {}))

    def __getitem__(self, key: Operation) -> Knowledge:
        return self._data.get(key, Knowledge.UNKNOWN)

    def __iter__(self) -> Iterator[Operation]:
        return iter(Operation)

    def __len__(self) -> int:
        return len(Operation)

    def supports(self, operation: Operation) -> bool:
        return self[operation] is Knowledge.SUPPORTED

    def __repr__(self) -> str:
        known = {op.value: k.value for op, k in self._data.items()}
        return f"Capabilities({known})"
