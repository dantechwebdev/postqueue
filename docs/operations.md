# PostQueue operations runbook

## Publishing states & outcomes

`ScheduledPost.state`: `draft → scheduled → publishing →` one of
`published`, `processing` (platform accepted, async confirmation pending —
TikTok publish_id / Instagram container), `failed`, `cancelled`, or
`needs_reconciliation` (ambiguous outcome: the platform may already have
accepted the post).

Normalized outcomes drive retries — never guess from error text:

| Outcome | Meaning | Worker action |
|---|---|---|
| published | platform confirmed live | notify success |
| processing | accepted, still processing | persist async id, poll status (bounded) |
| rejected | platform definitely refused | terminal failure |
| retryable | definitely not accepted | bounded retry, jittered backoff, Retry-After honored |
| permanent | validation/auth/config | terminal failure; reauthorize if token-related |
| unknown | timeout/disconnect/crash after send | **never auto-republish** → `needs_reconciliation` |

A user resolves `needs_reconciliation` in the queue after checking the
platform: *reconcile_published* (it did post), *reconcile_retry* (it did
not post — safe to send again), *reconcile_failed*, or cancel.

## Worker, leases, recovery

- Run at least one `python manage.py run_worker` process. Multiple workers
  are safe: claiming is a single conditional UPDATE; status polls are
  claimed the same way (prevents double Instagram `media_publish`).
- Each claim takes a lease (`PUBLISH_LEASE_SECONDS`, default 900) with
  heartbeats. `process_due` first recovers stale `publishing` posts:
  with a persisted platform publish id → resume polling; without one →
  `needs_reconciliation`. Stale posts are never blindly republished.
- Manual recovery: `python manage.py recover_stale_posts`
- Expired OAuth states / pending Meta connections:
  `python manage.py cleanup_oauth_states` (also runs opportunistically on
  OAuth start; schedule daily).
- Worker liveness is recorded in `WorkerHeartbeat` (`publisher`).

## Monitoring

- `python manage.py ops_report` prints JSON (queue depth, stale publishing,
  needs-reconciliation, 24h attempts/failures/unknown outcomes,
  reauthorization + expiring-token counts, storage, unprocessed billing
  events, worker heartbeats) and exits **2** when attention is needed —
  wire it to cron + your alerting.
- Admin dashboard shows the same snapshot.
- `LOG_FORMAT=json` for structured logs. Key events: `post_published`,
  `post_processing`, `post_failed`, `post_retry_scheduled`,
  `post_needs_reconciliation`, `stale_post_recovered`, `status_check_error`.
- Alert on: `needs_reconciliation > 0`, stale publishing > 0 for >15 min,
  worker heartbeat older than 2× poll interval, billing events unprocessed,
  failure-rate spikes per platform (PublishAttempt history).

## Production configuration (required)

Set `ENVIRONMENT=production`. The app **refuses to start** if any of these
are absent/unsafe, and `manage.py check --deploy` reports them as
`postqueue.E*` errors in any environment:

- `DJANGO_SECRET_KEY` (long random), `DJANGO_DEBUG=false`
- `DJANGO_ALLOWED_HOSTS` (real hostnames, no `*`)
- `TOKEN_ENCRYPTION_KEY` (dedicated Fernet key — rotating it invalidates
  stored OAuth tokens; users must reconnect accounts)
- `SITE_URL=https://…`, `DATABASE_URL` → PostgreSQL
- `MOCK_PUBLISHING=false`, `BILLING_DEV_MODE=false`
- Stripe: `STRIPE_SECRET_KEY` **and** `STRIPE_WEBHOOK_SECRET` together
- Platform credentials in pairs (`<PLATFORM>_CLIENT_ID` + `_SECRET`)
- Real `SUPPORT_EMAIL` / `LEGAL_ENTITY_NAME` before app review

Upload limits: app-level `MAX_UPLOAD_BYTES` (default 500 MB) plus
stream-to-disk thresholds; set the reverse-proxy body limit to match, e.g.
nginx `client_max_body_size 500m;` (and generous `proxy_read_timeout` for
large uploads). Media files are private (owner-only download view) unless
`PUBLIC_MEDIA_BASE_URL` points at a public media domain — TikTok/Meta
pull-from-URL publishing requires that verified public domain; understand
that anything under it is fetchable by URL.

## Deployment checklist

1. Managed Postgres + backups; run migrations as a release step.
2. Web (gunicorn) + worker as separate always-on processes.
3. Object storage for media (`MEDIA_STORAGE_BACKEND`) + CDN/public media
   domain if TikTok/Meta publishing is enabled.
4. Transactional email (`EMAIL_*`) for verification/password reset.
5. HTTPS at the edge; `SECURE_SSL_REDIRECT=true` or trusted proxy headers.
6. Stripe webhook endpoint `https://<domain>/billing/webhook/` + Customer
   Portal configured; test-mode end-to-end before live keys.
7. `ops_report` cron + log aggregation; uptime check on `/health/`.
8. Rollback: redeploy previous image; migrations are additive — do not
   roll back the database past `core.0005` without a backup restore plan.
   In-flight `processing` posts resume polling after restart; ambiguous
   posts surface as `needs_reconciliation`, never duplicates.

## Incident playbooks

- **Duplicate post reported**: check PublishAttempt history + audit log for
  the post; verify only one `processing`/`published` transition; if a
  platform accepted twice, delete the duplicate on-platform and file the
  attempt metadata. Do not "fix" by enabling blind retries.
- **Posts stuck processing**: check platform status manually, then
  `recover_stale_posts`; after `MAX_STATUS_CHECKS` (default 60) they move
  to `needs_reconciliation` automatically.
- **Token mass-expiry**: accounts flip to `requires_reauthorization`;
  users reconnect from Accounts. Check platform app status/approval first.
- **Billing webhook failures**: unprocessed BillingEvents in `ops_report`;
  Stripe retries automatically; handler errors roll back the idempotency
  record so retries reprocess. Never grant plans manually from a redirect.


## Meta Graph API version

All Facebook Login dialog, token, Page, and Instagram Graph API calls use the
single `META_GRAPH_API_VERSION` setting (default `v26.0`). Pin this to a
currently supported version in production and verify the Facebook Pages and
Instagram publishing flows against the exact version before changing it.
Do not scatter version literals through adapters.

## Docker production deployment

The Compose stack deliberately runs with `ENVIRONMENT=production`. Before
starting it, configure a public HTTPS `SITE_URL`, real allowed hostnames,
a URL-safe random Postgres password, Django secret, Fernet token-encryption
key, SMTP credentials and sender address. Generate the database password
with `openssl rand -hex 32` so it can safely appear in the PostgreSQL URL.
The web service waits for Postgres health and applies migrations; the worker
waits for the web health check so it does not race database migrations.
Both services receive the same platform, billing, email, database and
encryption configuration. Put a TLS reverse proxy in front of port 8000 and
set `CSRF_TRUSTED_ORIGINS` to the public HTTPS origin.
