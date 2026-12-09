# Ship24 tracking adapter (`ship24://`) — read-only

Status: **implemented for reading existing trackers; offline fixture-tested only.**

## Sources (checked 2026-12-09/10)

- <https://docs.ship24.com/getting-started/> (base URL and auth).
- <https://docs.ship24.com/trackers> (endpoints; tracking numbers are not unique).
- <https://docs.ship24.com/rate-limiter>.
- The quotas page.
- <https://docs.ship24.com/webhooks/authentication>.
- OpenAPI `info.version` 1.0.0. The interactive API reference renders client-side and was not readable.

## Facts used

- Base URL `https://api.ship24.com/public/v1`.
- Authentication: `Authorization: Bearer <api key>`.
- Endpoints:
  - `GET /trackers/{trackerId}/results` and `GET /trackers/search/{trackingNumber}/results`;
  - per the quotas page, **neither consumes tracker quota** and neither creates a tracker;
  - `POST /trackers` (creation) consumes quota and is not implemented.
- Envelope `{"data": {"trackings": [{tracker, shipment, events[], statistics}]}}`. Events arrive most recent
  first.
- Each event has `eventId`, `status` (raw text), `occurrenceDatetime`, `statusCode`, `statusCategory`,
  `statusMilestone` (never null), `location` and `order`. `occurrenceDatetime` comes in four forms:
  - local without offset;
  - with an offset;
  - UTC `Z`;
  - date only.
- Rate limit 10 requests/s on results endpoints. A 429 has a plain-text body and a `Retry-After` header.
- Error body `{"errors": [{code, message}], "data": null}`. Codes include `auth_invalid_api_key` (401),
  `quota_limit_reached` (403) and `tracker_not_found` (404).
- **No separate test environment**, so the adapter only accepts `?mode=live` and the host must pass
  `allow_live=True` / `ALLOW_LIVE: True`. These are reads of the account's own existing trackers.

## Mapping

| Ship24 `statusMilestone` | anyshipping |
| --- | --- |
| `pending` | `UNKNOWN` |
| `info_received` | `PRE_TRANSIT` |
| `in_transit` | `IN_TRANSIT` |
| `out_for_delivery` | `OUT_FOR_DELIVERY` |
| `failed_attempt` | `DELIVERY_FAILED` |
| `available_for_pickup` | `READY_FOR_PICKUP` |
| `delivered` | `DELIVERED` |
| `exception` | `EXCEPTION`, or `RETURN_TO_SENDER` when `statusCode == "exception_return"` |
| anything else | `UNKNOWN` + warning `unmapped_status` (never a terminal state) |

- Event identity, the raw `statusCode`/`statusMilestone` and the raw description are preserved.
- Events are reversed to oldest-first, numbered (`sequence`) and deduplicated by `eventId`.
- Timestamps: an offset or `Z` sets `occurred_at` (UTC). Otherwise `occurred_local` holds a naive datetime
  or a date. **No offset is invented.**
- Zero trackings returns a snapshot with `UNKNOWN` and warning `no_tracker`. Several trackings for one tracking
  number raise `InvalidRequest(code="ambiguous_tracking_reference")`: use the tracker id. A search
  resolves `TrackingRef.tracker_id` when unique.
- Reads are retried, bounded and honour `Retry-After`. The last 429 raises `ProviderRateLimited` with
  `retry_after`.

## Not implemented

- Tracker creation (`register_tracker`): it consumes paid quota, so it must be explicitly authorized. It is
  `UNSUPPORTED`.
- Webhooks: Ship24 authenticates them with a static `Authorization: Bearer <webhook secret>` and supports a
  7-day dual-secret rotation. When implemented, verification must be separate from parsing and use a
  constant-time comparison.
- Bulk tracking.

## Privacy

Only the tracker id or tracking number is sent. Do not query tracking numbers that do not belong to
shipments your organisation is authorized to follow.
