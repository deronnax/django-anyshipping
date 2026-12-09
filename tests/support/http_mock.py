"""Transport-boundary HTTP mocking with synthetic fixtures (no sockets involved)."""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:  # httpx is an optional extra; the core-only CI job runs without it
    import httpx
except ImportError:  # pragma: no cover
    httpx = None  # type: ignore[assignment]

from anyshipping.enums import Operation

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"


def load_fixture(provider: str, name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / provider / f"{name}.json").read_text(encoding="utf-8"))


def fixture_response(provider: str, name: str, **overrides: Any) -> httpx.Response:
    data = load_fixture(provider, name)
    status = overrides.pop("status", data["status"])
    headers = dict(data.get("headers") or {})
    if "raw" in data:
        return httpx.Response(status, headers=headers, content=data["raw"].encode())
    body = overrides.pop("body", data["body"])
    return httpx.Response(status, headers=headers, content=json.dumps(body).encode())


Responder = Callable[["httpx.Request"], "httpx.Response"]


@dataclass
class Route:
    method: str
    pattern: str
    operation: Operation
    responder: Responder | list[Responder]

    def matches(self, request: httpx.Request) -> bool:
        return (
            request.method == self.method
            and re.fullmatch(self.pattern, request.url.path) is not None
        )


@dataclass
class Router:
    routes: list[Route]
    requests: list[httpx.Request] = field(default_factory=list)
    calls: Counter[Operation] = field(default_factory=Counter)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        request.read()
        self.requests.append(request)
        for route in self.routes:
            if route.matches(request):
                self.calls[route.operation] += 1
                responder = route.responder
                if isinstance(responder, list):
                    if not responder:
                        raise AssertionError(
                            f"no more responses for {request.method} {request.url.path}"
                        )
                    responder = responder.pop(0)
                return responder(request)
        raise AssertionError(f"unexpected request {request.method} {request.url.path}")

    def clients(self) -> tuple[httpx.Client, httpx.AsyncClient]:
        transport = httpx.MockTransport(self)
        return httpx.Client(transport=transport), httpx.AsyncClient(transport=transport)

    def json_body(self, index: int = -1) -> Any:
        return json.loads(self.requests[index].content)


def fx(provider: str, name: str, **overrides: Any) -> Responder:
    return lambda request: fixture_response(provider, name, **overrides)
