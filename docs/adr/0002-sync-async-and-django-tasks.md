# ADR 0002 — Native sync + async interfaces, Django Tasks integration

- Status: accepted (revision of the original brief, which asked for synchronous-only v0.1)
- Date: 2026-12-10

## Context

The revised specification requires native synchronous and asynchronous interfaces from the start, with
Django naming (`quote` / `aquote`, `get_status` / `aget_status`). It asks for shared serialization,
validation and parsing, no duplicated provider implementations, and a clear distinction between native
async and thread-based wrappers. It also asks for Django 5.2 LTS support and optional Django 6.0+ Tasks
integration.

## Decision

### One implementation per provider: sans-I/O flows

Each HTTP adapter operation is a generator (a *flow*) that **yields** `HttpRequest` values and **receives**
`HttpResponse` values, then returns a domain result. Two drivers execute flows:

- `SyncTransport` uses `httpx.Client`;
- `AsyncTransport` uses `httpx.AsyncClient`.

Both share one `_Core` that holds request building, timeouts, retry decisions, `Retry-After` parsing,
response size limits and error classification. Transport exceptions are thrown *into* the flow
(`generator.throw`). This lets an adapter turn an ambiguous transport failure into a
`PurchaseOutcomeUnknown` with a provider-specific reconciliation reference, without knowing the execution
mode. Multi-step flows are supported by design.

`HttpShippingBackend` / `HttpTrackingBackend` derive `quote` and `aquote` (and so on) from the same flow.
They report `AsyncSupport.NATIVE`.

### Thread wrappers are explicit

`SyncShippingBackend` / `SyncTrackingBackend` let plugin authors write sync code only. Their `a*` methods
use `asyncio.to_thread`, and they report `AsyncSupport.THREAD_WRAPPER`. This is documented: cancelling the
awaiting task does **not** stop the underlying call, so a cancelled `apurchase` must be treated as an
unknown outcome.

### Lifecycle and ownership

- Both clients support `with` and `async with`. `close()` releases sync resources. `aclose()` releases
  both.
- `close()` raises if an *owned* `AsyncClient` is still open, rather than leaking it silently.
- Injected `http_client` / `async_http_client` objects are never closed by the library.
- An owned `AsyncClient` is bound to the event loop it was first used on. Using it from another loop
  raises `ConfigurationError(code="event_loop_mismatch")`. Clients are not thread-safe: create one per
  thread, task or loop.

### Paid operations keep their guarantees in both modes

The facade runs the same pure pre- and post-checks for sync and async calls: identity binding, request
fingerprint, expiry, idempotency key format and live authorization. Mutations are attempted once.
`asyncio.timeout` enforces the total deadline in async mode, and a timeout on a mutation maps to
`OperationOutcomeUnknown`. Cancellation propagates (`CancelledError` is never swallowed). Hosts reconcile
after a cancelled purchase.

### Django: four distinct concerns

| Concern | Provided by | anyshipping provides |
| --- | --- | --- |
| Asynchronous network I/O | `asyncio` + `httpx.AsyncClient` | `aquote`, `apurchase`, `aget_status`, … |
| Background execution | Django Tasks (6.0+) with a third-party backend; Django ships no production worker | `contrib.django.tasks.refresh_tracking`, `reconcile_purchase` (read-only) |
| Periodic scheduling | **not** Django Tasks; host cron, a task-backend scheduler, etc. | nothing (host-owned) |
| Webhook processing | host web framework (view, storage, deduplication) | `TrackingClient.receive_webhook`: authenticates, then parses, with no I/O (Ship24) |

- Django 5.2 LTS: settings, connections and system checks only.
- `anyshipping.contrib.django.tasks` raises `ImproperlyConfigured` on Django < 6.0.
- Tasks take and return JSON values (`model_dump(mode="json")`), because Django round-trips arguments
  through JSON.
- **No purchase or refund task is provided.** Paid operations must follow the host's explicit authorization
  and persisted-intent flow. Re-enqueueing a purchase after an unknown outcome would risk a double charge.
- No Celery, Huey, Redis or other queue dependency. Persistence of results and scheduling stay under host
  control.

## Consequences

- The conformance suite runs every contract test in both modes (`pytest-asyncio`).
- Transport tests cover retries, deadlines, cancellation, ownership and event-loop binding in both modes
  against the same expectations.
- Adapter code contains no `async`/`await` at all, so sync and async behaviour cannot drift apart.
