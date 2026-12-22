# PostQueue — Social Media Auto-Publishing SaaS

A production-oriented, multi-user SaaS for automated social media publishing:
connect social accounts via official OAuth, upload draft videos/images/text,
organize them into a queue, and publish automatically at configurable
intervals (e.g. 30 videos, 1/day at 18:00, to TikTok + Facebook + YouTube,
until the queue is empty).

## Stack and rationale

| Choice | Why |
|---|---|
| **Django 5.2 (Python 3.12) monolith** | Batteries-included auth, sessions, CSRF, ORM, migrations, admin; one codebase to maintain; cheap to host. |
| **Django templates + vanilla CSS/JS** | No frontend build step, fast pages, easy to extend; swap in HTMX/React later if needed. |
| **SQLite (dev) → Postgres (prod)** | Zero-config locally; `DATABASE_URL` switches to Postgres with no code change. |
| **DB-backed job queue + `run_worker` command** | Persistent scheduled jobs with atomic claiming/idempotency, **no Redis/Celery bill**. Scaling path: run more worker processes (claiming is concurrency-safe), then move to Celery/SQS + Redis if throughput demands it — the `process_due()` service boundary stays the same. |
| **Local media + storage abstraction** | Works anywhere; set `MEDIA_STORAGE_BACKEND` (e.g. django-storages S3) + `PUBLIC_MEDIA_BASE_URL` for object storage in production. |
| **Official-API adapters** (`core/integrations.py`) | One independent adapter per platform; stdlib HTTP only, no SDK lock-in. Unconfigured/unapproved platforms report their status honestly and never fake success. |
| **`cryptography` (Fernet)** | Authenticated encryption for OAuth tokens at rest. |
| **Stripe (official SDK, hosted Checkout + Customer Portal)** | No card data ever touches this server; plans are granted only by signature-verified, idempotent webhooks. Config-gated: no keys = manual mode with honest “not configured” states. |

Dependencies are pinned in `requirements.txt` (Django, gunicorn, psycopg,
cryptography, stripe). No other services required.

## Quick start (development)

```bash
cd social-publishing-saas
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python manage.py migrate
.venv/bin/python manage.py seed_demo        # demo user + mock accounts + drafts
.venv/bin/python manage.py runserver        # http://127.0.0.1:8000
# in a second terminal:
.venv/bin/python manage.py run_worker       # background publisher (polls every 30s)
```

**Demo login:** username `demo` / email `demo@example.com`, password
`DemoPass123!` (Professional plan, Africa/Lagos timezone, two Mock accounts,
sample drafts, one post due immediately — run the worker to watch it publish).
Mock publishing is enabled only when `MOCK_PUBLISHING=true` or `DEBUG=true`.

## Tests

```bash
.venv/bin/python manage.py test -v 2
```

Tests cover registration/email verification, workspace isolation
(cross-user access returns 404), media upload/validation, scheduling +
timezone conversion (Africa/Lagos 18:00 → 17:00 UTC), 30-draft bulk interval
distribution, worker publishing via Mock, duplicate-prevention/atomic claim,
retry-then-fail, paused queue, token expiry → `requires_reauthorization`,
unconfigured-platform honest failure, OAuth state validation/single-use,
adapter status/authorize URLs, mock disabled in production mode, token
encryption, account/schedule quotas, admin staff-only access, queue
reorder/pause, all key pages returning 200, and Stripe billing with a mocked
SDK (`core/test_billing.py`, no network): checkout with server-side prices,
duplicate-subscription prevention, portal redirect, webhook signature/idempotency,
plan activation/upgrade/cancellation downgrade, past-due handling, and
`setup_stripe` idempotency. `core/test_hardening.py` adds regression tests
for TikTok/Instagram async processing + status polling, ambiguous-outcome
reconciliation (accept-then-disconnect, stale leases, two workers), X PKCE,
YouTube chunked resumable upload, media signature validation, adversarial
workspace isolation, entitlement fallback, and Stripe refund/out-of-order/
unpaid-checkout handling. All platform/Stripe HTTP in tests is mocked — no
integration is verified against a real platform API yet.

## How publishing works

1. Drafts (video/image/text + caption/hashtags) live in the media library.
2. Bulk scheduling expands drafts × accounts × dates into individual
   `ScheduledPost` records (states: draft/scheduled/publishing/processing/
   needs_reconciliation/published/failed/cancelled), each with a unique
   idempotency key, position, optional
   per-platform caption override, and UTC `scheduled_at` computed from the
   user's timezone.
3. `run_worker` (separate process; `--once` for cron/tests) atomically claims
   due posts under a lease (`scheduled → publishing` conditional update, so
   concurrent workers/restarts cannot double-publish), validates content
   against platform rules, refreshes tokens when possible (with rotation),
   calls the official API, and routes the normalized outcome
   (published/processing/rejected/retryable/permanent/unknown): async
   platforms (TikTok, Instagram containers) persist their publish/container
   id and are polled until the platform confirms — initialization alone is
   never "published"; ambiguous outcomes (timeout/crash after send, stale
   lease) go to `needs_reconciliation` and are never blindly republished;
   retryable failures use bounded jittered backoff (rate limits honor
   `Retry-After`); expired/revoked tokens mark `requires_reauthorization`;
   users are notified only on confirmed publish or terminal failure. Queue
   can be paused globally or per post; posts can be reordered (↑/↓ swaps
   publish order), cancelled, retried, reconciled, and rescheduled from the
   calendar. See `docs/operations.md` for the full state machine, monitoring
   (`ops_report`), recovery commands, and production config gate.

## Plans, quotas, billing

`Plan` is a configurable model (seeded Free/Starter/Professional via data
migration): connected-account limit, scheduled-posts/month, storage bytes,
bulk/recurring/analytics flags, workspace count, and `stripe_price_id`.
Quotas are enforced on connect, upload, and schedule.

Billing is live Stripe (`core/billing.py`, official SDK): hosted **Checkout**
for subscribing, the **Customer Portal** for plan switching/cancellation/
payment methods, and a signature-verified, idempotent **webhook**
(`/billing/webhook/`) that is the only thing that grants or changes a plan —
the browser success redirect never does. Prices are always resolved
server-side (`Plan.stripe_price_id` or `STRIPE_PRICE_*` env overrides), an
existing live subscription blocks a second Checkout (users are sent to the
portal instead), failed payments set `past_due` and keep the plan, and
cancellation downgrades the workspace to Free. With no Stripe keys the app
runs in manual mode and the billing page honestly says Stripe is not
configured. In dev/admin mode (`BILLING_DEV_MODE=true`, or staff) the billing
page also offers clearly-labelled no-payment plan switching — disable
`BILLING_DEV_MODE` in production.

## Stripe billing — go-live

1. **Create a Stripe account** at stripe.com and complete its activation
   (business details, payout bank account, identity/tax information as Stripe
   requests). Whether Stripe supports payouts for your country/business setup,
   and your tax obligations, are determined by your Stripe account — check
   Stripe's own eligibility pages for your situation.
2. **Get test keys first**: Stripe Dashboard → Developers → API keys. Copy the
   **test** secret key (`sk_test_...`) and publishable key (`pk_test_...`).
3. **Set environment variables** on your host (never commit them):
   `STRIPE_SECRET_KEY`, `STRIPE_PUBLISHABLE_KEY`, `STRIPE_WEBHOOK_SECRET`
   (from step 5), and optionally `BILLING_PROVIDER=stripe` (default: stripe
   when a secret key is set, otherwise manual). Set `SITE_URL` to your public
   HTTPS URL — Checkout/Portal return URLs are built from it.
4. **Create products/prices**: run
   `python manage.py setup_stripe --dry-run` to preview, then
   `python manage.py setup_stripe`. It idempotently creates/finds a monthly
   USD price per paid plan by lookup key (`postqueue_starter_monthly`,
   `postqueue_professional_monthly`, from `Plan.price_cents`) and stores the
   price id on the plan. It refuses to run without `STRIPE_SECRET_KEY` and
   warns if the key is live. (Alternative: create prices manually in the
   Dashboard and set `STRIPE_PRICE_STARTER` / `STRIPE_PRICE_PROFESSIONAL`.)
5. **Configure the webhook**: Dashboard → Developers → Webhooks → Add
   endpoint, URL `https://your-domain.com/billing/webhook/`, events:
   `checkout.session.completed`, `customer.subscription.created`,
   `customer.subscription.updated`, `customer.subscription.deleted`,
   `invoice.paid`, `invoice.payment_failed`. Copy the endpoint's signing
   secret (`whsec_...`) into `STRIPE_WEBHOOK_SECRET`. For local testing use
   the Stripe CLI: `stripe listen --forward-to localhost:8000/billing/webhook/`
   and use the `whsec_...` it prints.
6. **Configure the Customer Portal**: Dashboard → Settings → Billing →
   Customer portal. Enable subscription cancellation and plan switching
   (add the Starter/Professional products/prices), and payment-method updates.
7. **Test end-to-end in test mode**: register a user, open Billing, subscribe
   with test card `4242 4242 4242 4242` (any future expiry/CVC), and confirm
   the plan activates (via webhook — check Dashboard → Webhooks for 200s),
   then switch/cancel via “Manage billing” and confirm the downgrade to Free
   after cancellation. Test a failed payment with card `4000 0000 0000 0341`.
8. **Go live**: repeat steps 4–6 with **live** keys (`sk_live_...` /
   `pk_live_...`, a live webhook endpoint + its `whsec_...`, live portal
   settings), set `BILLING_DEV_MODE=false`, and redeploy. Test-mode and
   live-mode objects are separate — `setup_stripe` must be run once per mode.

## Platform integrations & approval

Set credentials + approval state per platform in env (see `.env.example`):
`<PLATFORM>_CLIENT_ID`, `<PLATFORM>_CLIENT_SECRET`,
`<PLATFORM>_APPROVAL=approved|awaiting|restricted`. Statuses surfaced in UI:
`not_configured`, `awaiting_approval`, `connected`, `publishing_enabled`,
`publishing_restricted`, `requires_reauthorization`. The app stays fully
functional for approved platforms while others are in review. OAuth redirect
URI for every platform: `$SITE_URL/accounts/oauth/<platform>/callback/`.

| Platform | Scopes requested | Publishing implementation | Approval notes |
|---|---|---|---|
| TikTok | `user.info.basic, video.publish, video.upload` | Content Posting API `PULL_FROM_URL` init (needs verified public media domain) | Requires Content Posting API audit; unaudited apps post privately only. Video only. |
| Facebook Page | `pages_manage_posts, pages_read_engagement, pages_show_list` | Graph API `/{page}/feed|photos|videos` | Meta app review required. Target is a Page (Page ID + Page token). |
| Instagram Professional | `instagram_basic, instagram_content_publish, pages_show_list, pages_read_engagement, pages_read_user_content` | Graph container → `media_publish` (Reels for video) | Business/Creator only; Meta app review; media fetched by public URL. |
| YouTube | `youtube.upload, youtube.readonly` | Resumable upload (init + PUT bytes) | Google OAuth verification + API quota; unverified apps upload private. Video only. |
| X | `tweet.read, tweet.write, users.read, offline.access` | API v2 `POST /2/tweets` (text) | Write access needs paid developer tier; media upload needs chunked media endpoint/elevated access (adapter reports restricted for media). |
| LinkedIn | `openid, profile, w_member_social` | UGC Posts API (text) | Member posting via `w_member_social`; org posting needs Marketing Developer Platform approval. |

**Meta/TikTok approval kit:** `docs/approvals/meta-tiktok.md` is the
copy-paste submission kit (console settings, permission justifications,
screencast scripts, env vars, user-only checklist), with the app icon at
`docs/approvals/postqueue-icon-1024.png`. In code: public `/privacy/`,
`/terms/`, `/data-deletion/` pages (set `SUPPORT_EMAIL` + `LEGAL_ENTITY_NAME`),
Meta Page/Instagram asset selection after Facebook Login, and TikTok
per-post settings (creator-chosen privacy with nothing preselected,
comment/duet/stitch off by default, commercial-content disclosure, express
Music Usage Confirmation; publishing refuses unconfirmed posts and forces
`SELF_ONLY` until the Direct Post audit passes).

**Honest go-live checklist:** create each developer app, pass each platform's
review/audit, set credentials + `APPROVAL=approved`, serve media from a public
verified domain (`PUBLIC_MEDIA_BASE_URL`) for TikTok/Meta pull-from-URL flows,
and complete X PKCE verifier storage hardening for your exact app
configuration. Until then those platforms show
`not_configured`/`awaiting_approval` and scheduled posts to them fail honestly
with a clear error — nothing is simulated in production.

## Security

- Passwords hashed by Django; email verification + password reset tokens;
  secure session cookies (auto-secure when `DEBUG=false`), CSRF everywhere,
  clickjacking/nosniff/HSTS headers, auth-endpoint rate limiting.
- Every object query is workspace-scoped; cross-user access 404s (tested).
- OAuth tokens Fernet-encrypted at rest (`TOKEN_ENCRYPTION_KEY` required in
  production), never rendered in UI/admin/logs; disconnect deletes tokens.
- Uploads: file-signature verification + extension/MIME consistency,
  image dimension / video metadata (ffprobe) inspection, size caps, random
  storage names, private files served only to the owner with nosniff/CSP,
  no code execution from media.
- X OAuth uses per-request PKCE (S256; verifier Fernet-encrypted, bound to
  the one-time OAuth state). Meta Page/IG selection verifies the Page token
  and Instagram account type before saving. `ENVIRONMENT=production`
  refuses to boot on unsafe config (see `docs/operations.md`).
- Audit log for auth, connections, scheduling, publishing, billing, admin.
- Secrets only via environment; `.env.example` documents them; never commit
  real credentials.

## Deployment

Docker (web + worker + Postgres):

```bash
export DJANGO_SECRET_KEY=... TOKEN_ENCRYPTION_KEY=... POSTGRES_PASSWORD=...
docker compose up --build
```

Or manually: Postgres via `DATABASE_URL`, `collectstatic`, gunicorn for web,
and `python manage.py run_worker` as a second always-on process (systemd,
Fly/Railway/Render worker, etc.). Put media on object storage
(`MEDIA_STORAGE_BACKEND` + `PUBLIC_MEDIA_BASE_URL`), SMTP via `EMAIL_*`,
HTTPS via your proxy (`SECURE_SSL_REDIRECT=true` behind TLS), and schedule
database backups (e.g. `pg_dump` cron / managed Postgres snapshots). Error
monitoring: point `LOGGING` at your aggregator or add Sentry SDK.

## Project layout

```
config/            settings (env-driven), urls, wsgi/asgi
core/models.py     Plan, Workspace, Profile, Subscription, SocialAccount,
                   Draft, ScheduledPost, PublishAttempt, Notification,
                   AuditLog, OAuthState
core/integrations.py  platform adapters + validation rules + error taxonomy
core/services.py   quotas, bulk scheduling, worker engine
core/billing.py    Stripe Checkout/Portal/webhooks (idempotent, verified)
core/management/commands/setup_stripe.py  create Stripe products/prices
core/views.py      dashboard, accounts/OAuth, media, queue, calendar,
                   history, notifications, settings, billing, admin
core/crypto.py     Fernet token encryption
core/management/commands/run_worker.py   background publisher
core/management/commands/seed_demo.py    demo data
core/tests.py, test_billing.py, test_approvals.py, test_hardening.py
                   automated tests (platform/Stripe HTTP mocked)
```

## Known limitations

- X/LinkedIn adapters publish text only (media endpoints need extra platform
  access); TikTok/Meta media flows need a public verified media URL.
- Meta/TikTok live publishing still needs your developer apps, Meta Business
  Verification + App Review, and TikTok Direct Post audit + media-domain
  verification (see `docs/approvals/meta-tiktok.md`).
- Analytics is a plan flag + history/stats today, not platform metrics sync.
- Stripe billing is implemented and tested with a mocked SDK, but no live
  Stripe account is connected yet: go-live needs your keys, webhook endpoint,
  and Customer Portal configuration (see “Stripe billing — go-live”). Prices
  are USD monthly; trials, coupons beyond Checkout promotion codes, and
  tax collection (Stripe Tax) are not wired up.
- Single workspace per user in UI (plan model already supports more).
- Calendar rescheduling is form-based (no drag-and-drop yet).
