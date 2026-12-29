# Print Management Scoped Webhooks

**Print Management webhooks are not sent:** subscriptions can be kept, but nothing is delivered.

Print management webhooks are an **opt-in** extension (`print_management.extensions: ["webhooks"]`). When not enabled in the active print management configuration, all webhook endpoints return `404 Not Found` before touching the database.

## Opt-In Configuration

With the `enterprise` and `print_management` Features on, enable the extension alongside a print management profile:

```bash
sudo spoolwarden config set print_management.profile full_production
sudo spoolwarden config set print_management.extensions '["webhooks"]'
```

## Versioned API (`API_VERSION = "1"`)

When `webhooks` is not configured in the active local policy, all `/api/production/v1/webhooks*` endpoints return `404 Not Found` before authentication, RBAC, or body reads. When configured, requests pass through the full `_authed` middleware stack (custom auth/authz, paired/user/service-account auth, global Admin IP allowlist, account restrictions, RBAC + `auth.denied`, step-up MFA `admin_function` AAL2/max-age, and `event_sink.acting(actor)`) and scoped PostgreSQL authorization:

- `GET /api/production/v1/webhooks` (`production.events.view`, `op="read_own"`) — List subscriptions owned by the caller. Available to authenticated human users and `read_own` service accounts, including during `draining`.
- `POST /api/production/v1/webhooks` (`production.gateway.manage`, `min_level=2`, `op="status"`) — Create a scoped subscription bound to `(owner_id, project_key, pool_id)`. Requires a human `user` principal (service accounts receive `403`). Rejects `"*"` wildcards for `project_key` and `pool_id` (`400`), validates `project_key` and `pool_id` visibility in PostgreSQL, returns `503` during `draining`, and returns `signing_secret` **once** on creation.
- `GET /api/production/v1/webhooks/{id}` (`production.events.view`, `op="read_own"`) — Fetch a subscription and its dead-letter entries (returns `404` for foreign owners). Available to human users and `read_own` service accounts, including during `draining`.
- `DELETE /api/production/v1/webhooks/{id}` (`production.gateway.manage`, `min_level=2`, `op="status"`) — Revoke a subscription, clear its sealed secret, purge queued deliveries, and block future delivery or replay. Requires a human `user` principal (`403` for service accounts) and remains available during `draining`.
- `POST /api/production/v1/webhooks/{id}/replay` (`production.gateway.manage`, `min_level=2`, `op="status"`) — Replay a queued or dead-lettered `delivery_id` with a fresh timestamp and the original idempotency key. Requires a human `user` principal (`403` for service accounts), returns `503` during `draining`, and executes outbound network I/O outside any PostgreSQL transaction.

## Allowed Event Kinds

- `job.held`
- `job.approved`
- `attempt.state_changed`
- `command.admitted`
- `command.reconciled`
- `maintenance.changed`
- `work_order.updated`

## Egress Allowlist and Public-Only SSRF Guard

Destination URLs and allowlist entries must:
1. Use `https://` with a valid host and no embedded credentials (`user:pass@` or credential query parameters).
2. Pass `enterprise.egress.host_refused(host) is None` and public-only IP checks (`_assert_public_address`), rejecting non-global, private, loopback, link-local, multicast, reserved, unspecified, CGNAT (`100.64.0.0/10`), IPv4-mapped IPv6 (`::ffff:0:0/96`), 6to4, Teredo, and NAT64 (`64:ff9b::/96`, `64:ff9b:1::/48`) addresses, as well as wildcard IP/numeric suffixes (such as `*.168.1.1`).
3. Match the explicit configured `egress_allowlist` in `webhooks.json` (which defaults to empty, denying arbitrary destinations).
4. Resolve via `socket.getaddrinfo` at delivery time, fail if empty or if any returned address is non-public (blocking mixed-DNS rebinding), and connect directly to the pinned socket address with TLS SNI verification — never delegating DNS resolution to an enterprise proxy and never following `3xx` redirects.

## Secret Redaction

Outbound payloads are recursively redacted before serialization:
- Keys containing `secret`, `token`, `password`, `passwd`, `access_code`, `authorization`, `cookie`, `private_key`, `api_key`, `client_secret`, `signing_secret`, `bearer`, or `auth` are replaced with `[REDACTED]`.
- IPv4 addresses, `host:port` endpoints, URL userinfo, `Bearer`/`Basic` tokens, and inline `key=value` credentials are stripped from string values.

## HMAC-SHA256 Signing

Every delivery includes:
- `X-Spoolwarden-Webhook-Version: 1`
- `X-Spoolwarden-Delivery-Id`
- `X-Spoolwarden-Idempotency-Key`
- `X-Spoolwarden-Timestamp`
- `X-Spoolwarden-Signature-256: sha256=<hex>`

The signature is computed using HMAC-SHA256 with the subscription's `signing_secret` over:

```text
f"{timestamp}.{delivery_id}.".encode("utf-8") + body_bytes
```

## Idempotency, Bounded Retries, Dead-Letter Queue, and Revocation

- **Per-Owner Idempotency:** Deliveries are deduplicated per `(subscription_id, idempotency_key)` with `seen_idempotency_by_owner[owner_id]` capped at `MAX_SEEN_PER_OWNER = 1000` per owner.
- **Per-Owner Bounded Queue:** Pending deliveries are capped at `MAX_QUEUE_PER_OWNER = 500` per owner.
- **Bounded Retries:** Failed deliveries retry up to `MAX_RETRY_ATTEMPTS = 4` times with exponential backoff (`min(1.0 * 2**attempt, 30.0)` seconds), with `last_error` redacted before persistence.
- **Per-Owner Bounded Dead-Letter Queue:** Failed deliveries after max retries move to the dead-letter queue, capped at `MAX_DLQ_PER_OWNER = 100` entries per owner (oldest entries for that owner are evicted and `dropped_by_owner[owner_id]` is incremented without affecting or exposing other owners).
- **Revocation:** Revoking a subscription sets `revoked_at`, clears `secret_sealed`, purges pending deliveries from the queue, and rejects subsequent deliveries and replay requests (`409`).
- **Storage:** State is persisted atomically with `0600` permissions under `<state>/print-management/webhooks.json`.
