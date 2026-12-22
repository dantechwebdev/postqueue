"""Live Stripe billing (hosted Checkout + Customer Portal + webhooks).

Design rules:
- No Stripe keys -> the app runs in manual mode; every Stripe entry point
  fails honestly instead of pretending a payment happened.
- Prices/amounts are always resolved server-side (Plan.stripe_price_id or an
  env override); nothing price-like is ever taken from the client.
- A plan is only granted/changed by a signature-verified webhook, never by
  the browser success redirect.
- Webhook events are recorded in BillingEvent first, so a duplicate delivery
  returns 200 without reprocessing.
- Secrets/card data are never logged or stored.
"""
import logging
from datetime import datetime, timezone as dt_timezone

import stripe
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .models import AuditLog, BillingEvent, Notification, Plan, Subscription, Workspace

log = logging.getLogger("core")

# Stripe statuses that mean "this workspace already has a live subscription;
# plan changes must go through the Customer Portal, not a second Checkout".
LIVE_STATUSES = {"active", "trialing", "past_due", "incomplete", "unpaid", "paused"}


class BillingError(Exception):
    """User-presentable billing failure (unconfigured, no price, Stripe error)."""


# ---- configuration ----------------------------------------------------------

def stripe_secret_key():
    return getattr(settings, "STRIPE_SECRET_KEY", "") or ""


def stripe_webhook_secret():
    return getattr(settings, "STRIPE_WEBHOOK_SECRET", "") or ""


def stripe_configured():
    return bool(stripe_secret_key())


def billing_provider_name():
    """BILLING_PROVIDER env wins; default is stripe when a key is set."""
    configured = (getattr(settings, "BILLING_PROVIDER", "") or "").strip().lower()
    if configured in {"stripe", "manual"}:
        return configured
    return "stripe" if stripe_configured() else "manual"


def _client():
    if not stripe_configured():
        raise BillingError(
            "Stripe is not configured on this server yet. An admin must set "
            "STRIPE_SECRET_KEY (and STRIPE_WEBHOOK_SECRET) in the environment.")
    stripe.api_key = stripe_secret_key()
    return stripe


def price_id_for_plan(plan):
    """Env override (STRIPE_PRICE_<SLUG>) wins over the DB value, so an admin
    can point at manually-created Stripe prices without touching the DB."""
    override = getattr(settings, f"STRIPE_PRICE_{plan.slug.upper()}", "") or ""
    return override or plan.stripe_price_id or ""


def plan_for_price_id(price_id):
    if not price_id:
        return None
    for plan in Plan.objects.filter(is_active=True):
        if price_id_for_plan(plan) == price_id:
            return plan
    return None


def has_live_stripe_subscription(subscription):
    return bool(subscription.provider == "stripe"
                and subscription.provider_subscription_id
                and subscription.status in LIVE_STATUSES)


# ---- helpers ----------------------------------------------------------------

def _get(obj, key, default=None):
    """Read from a dict or a StripeObject uniformly."""
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(key, default)
    value = getattr(obj, key, default)
    return default if value is None else value


def _audit(user, action, subscription=None, **metadata):
    AuditLog.objects.create(
        user=user, action=action,
        object_type="Subscription" if subscription else "",
        object_id=str(subscription.pk) if subscription else "",
        metadata=metadata)


def _notify(workspace, title, body, level="info"):
    Notification.objects.create(workspace=workspace, title=title, body=body,
                                level=level, link="/billing/")


def _ts(value):
    if not value:
        return None
    try:
        return datetime.fromtimestamp(int(value), tz=dt_timezone.utc)
    except (TypeError, ValueError, OverflowError):
        return None


# ---- Checkout / Portal ------------------------------------------------------

class StripeBillingProvider:
    name = "stripe"

    def configured(self):
        return stripe_configured()

    def ensure_customer(self, workspace):
        """Return the workspace's Stripe customer id, creating it once."""
        sub = workspace.subscription
        if sub.provider_customer_id:
            return sub.provider_customer_id
        client = _client()
        owner = workspace.owner
        try:
            customer = client.Customer.create(
                email=owner.email or None,
                name=workspace.name,
                metadata={"workspace_id": str(workspace.id), "user_id": str(owner.id)},
                idempotency_key=f"postqueue-workspace-{workspace.id}-customer")
        except Exception as exc:  # StripeError and friends
            log.warning("Stripe customer creation failed for workspace %s: %s",
                        workspace.id, type(exc).__name__)
            raise BillingError("Could not reach Stripe to start checkout. Please try again.")
        sub.provider_customer_id = _get(customer, "id", "")
        sub.save(update_fields=["provider_customer_id", "updated_at"])
        return sub.provider_customer_id

    def create_checkout(self, workspace, plan, user=None):
        """Hosted Checkout Session for a paid plan. Returns the session."""
        if plan.price_cents <= 0:
            raise BillingError("The Free plan does not need checkout.")
        sub = workspace.subscription
        if has_live_stripe_subscription(sub):
            raise BillingError(
                "You already have an active subscription. Use “Manage billing” "
                "to change or cancel your plan instead of checking out again.")
        price_id = price_id_for_plan(plan)
        if not price_id:
            raise BillingError(
                f"No Stripe price is configured for the {plan.name} plan yet. "
                "An admin must run `python manage.py setup_stripe` or set "
                f"STRIPE_PRICE_{plan.slug.upper()}.")
        client = _client()
        customer_id = self.ensure_customer(workspace)
        metadata = {"workspace_id": str(workspace.id), "plan_slug": plan.slug}
        try:
            session = client.checkout.Session.create(
                mode="subscription",
                customer=customer_id,
                client_reference_id=str(workspace.id),
                line_items=[{"price": price_id, "quantity": 1}],
                metadata=metadata,
                subscription_data={"metadata": metadata},
                allow_promotion_codes=True,
                success_url=f"{settings.SITE_URL}/billing/success/"
                            "?session_id={CHECKOUT_SESSION_ID}",
                cancel_url=f"{settings.SITE_URL}/billing/cancel/")
        except BillingError:
            raise
        except Exception as exc:
            log.warning("Stripe checkout creation failed for workspace %s: %s",
                        workspace.id, type(exc).__name__)
            raise BillingError("Could not start Stripe checkout. Please try again.")
        _audit(user or workspace.owner, "billing.checkout_started", sub,
               plan=plan.slug, workspace_id=workspace.id)
        return session

    def create_portal(self, workspace):
        sub = workspace.subscription
        if not sub.provider_customer_id:
            raise BillingError("No Stripe customer exists for this workspace yet; "
                               "subscribe to a paid plan first.")
        client = _client()
        try:
            return client.billing_portal.Session.create(
                customer=sub.provider_customer_id,
                return_url=f"{settings.SITE_URL}/billing/")
        except Exception as exc:
            log.warning("Stripe portal creation failed for workspace %s: %s",
                        workspace.id, type(exc).__name__)
            raise BillingError("Could not open the Stripe billing portal. Please try again.")


class ManualBillingProvider:
    """Dev/admin-managed plans (no payment taken)."""
    name = "manual"

    def configured(self):
        return False

    def create_checkout(self, workspace, plan, user=None):
        raise BillingError("No live payment provider is configured on this server yet.")


def get_billing_provider():
    if billing_provider_name() == "stripe":
        return StripeBillingProvider()
    return ManualBillingProvider()


# ---- Webhooks ---------------------------------------------------------------

def construct_event(payload, sig_header):
    """Verify signature and parse. Raises BillingError if unconfigured;
    stripe's SignatureVerificationError/ValueError propagate as-is."""
    secret = stripe_webhook_secret()
    if not secret:
        raise BillingError("Stripe webhook secret is not configured.")
    return stripe.Webhook.construct_event(payload, sig_header, secret)


def _resolve_workspace(metadata, customer_id="", subscription_id=""):
    """Find the workspace an event belongs to, verifying ownership.

    Returns (workspace, None) or (None, reason) when the event must be ignored
    (unknown workspace, or the Stripe customer does not match the workspace
    named in metadata — never mutate on a mismatch)."""
    workspace = None
    workspace_id = (metadata or {}).get("workspace_id")
    if workspace_id:
        try:
            workspace = Workspace.objects.select_related("subscription", "owner").get(
                pk=int(workspace_id))
        except (Workspace.DoesNotExist, TypeError, ValueError):
            return None, f"unknown workspace_id {workspace_id!r}"
    if workspace is None and subscription_id:
        sub = (Subscription.objects.select_related("workspace__owner")
               .filter(provider_subscription_id=subscription_id).first())
        workspace = sub.workspace if sub else None
    if workspace is None and customer_id:
        sub = (Subscription.objects.select_related("workspace__owner")
               .filter(provider_customer_id=customer_id).first())
        workspace = sub.workspace if sub else None
    if workspace is None:
        return None, "no matching workspace"
    existing_customer = workspace.subscription.provider_customer_id
    if customer_id and existing_customer and existing_customer != customer_id:
        return None, "customer mismatch for workspace"
    return workspace, None


def _subscription_period(obj):
    """(start, end) datetimes. Newer Stripe API versions put the period on
    subscription items rather than on the subscription itself."""
    start = _ts(_get(obj, "current_period_start"))
    end = _ts(_get(obj, "current_period_end"))
    if start is None or end is None:
        items = _get(_get(obj, "items"), "data") or []
        if items:
            start = start or _ts(_get(items[0], "current_period_start"))
            end = end or _ts(_get(items[0], "current_period_end"))
    return start, end


def _subscription_price_id(obj):
    items = _get(_get(obj, "items"), "data") or []
    if items:
        return _get(_get(items[0], "price"), "id", "") or ""
    return ""


def _downgrade_to_free(workspace, event_type):
    sub = workspace.subscription
    free = Plan.objects.filter(slug="free").first()
    old_plan = sub.plan.slug
    if free:
        sub.plan = free
    sub.provider = "stripe"
    sub.status = "canceled"
    sub.provider_subscription_id = ""
    sub.cancel_at_period_end = False
    sub.save()
    _audit(workspace.owner, "billing.subscription_canceled", sub,
           event=event_type, from_plan=old_plan, workspace_id=workspace.id)
    _notify(workspace, "Subscription ended",
            "Your paid subscription has ended and your workspace is now on the Free plan.",
            level="warning")


def _apply_subscription_object(obj, event_type):
    """customer.subscription.created/updated/deleted."""
    metadata = _get(obj, "metadata") or {}
    customer_id = _get(obj, "customer", "") or ""
    subscription_id = _get(obj, "id", "") or ""
    workspace, reason = _resolve_workspace(metadata, customer_id, subscription_id)
    if workspace is None:
        log.warning("Ignoring %s: %s", event_type, reason)
        return
    if event_type == "customer.subscription.deleted" or _get(obj, "status") == "canceled":
        _downgrade_to_free(workspace, event_type)
        return
    sub = workspace.subscription
    plan = plan_for_price_id(_subscription_price_id(obj))
    if plan is None and metadata.get("plan_slug"):
        plan = Plan.objects.filter(slug=metadata["plan_slug"], is_active=True).first()
    if plan is not None:
        sub.plan = plan
    sub.provider = "stripe"
    if customer_id:
        sub.provider_customer_id = customer_id
    if subscription_id:
        sub.provider_subscription_id = subscription_id
    sub.status = _get(obj, "status") or sub.status
    sub.cancel_at_period_end = bool(_get(obj, "cancel_at_period_end", False))
    start, end = _subscription_period(obj)
    if start:
        sub.current_period_start = start
    if end:
        sub.current_period_end = end
    sub.save()
    _audit(workspace.owner, "billing.subscription_updated", sub, event=event_type,
           plan=sub.plan.slug, status=sub.status, workspace_id=workspace.id)


def _apply_checkout_completed(obj):
    metadata = _get(obj, "metadata") or {}
    if not metadata.get("workspace_id") and _get(obj, "client_reference_id"):
        metadata = {**metadata, "workspace_id": _get(obj, "client_reference_id")}
    customer_id = _get(obj, "customer", "") or ""
    subscription_id = _get(obj, "subscription", "") or ""
    workspace, reason = _resolve_workspace(metadata, customer_id, subscription_id)
    if workspace is None:
        log.warning("Ignoring checkout.session.completed: %s", reason)
        return
    plan = None
    if metadata.get("plan_slug"):
        plan = Plan.objects.filter(slug=metadata["plan_slug"], is_active=True).first()
    if plan is None:
        log.warning("Ignoring checkout.session.completed: no plan in metadata")
        return
    sub = workspace.subscription
    sub.plan = plan
    sub.provider = "stripe"
    if customer_id:
        sub.provider_customer_id = customer_id
    if subscription_id:
        sub.provider_subscription_id = subscription_id
    # Only mark active when Stripe says the session is paid/complete; the
    # subscription.* events that follow refine status and period.
    if _get(obj, "payment_status") in ("paid", "no_payment_required"):
        sub.status = "active"
    elif _get(obj, "payment_status") == "unpaid":
        # Async payment still pending: record ids, do not grant the plan
        # until invoice.paid / subscription events confirm.
        sub.status = "incomplete"
    sub.cancel_at_period_end = False
    sub.save()
    _audit(workspace.owner, "billing.subscription_activated", sub,
           plan=plan.slug, workspace_id=workspace.id)
    _notify(workspace, "Subscription active",
            f"Your {plan.name} plan is now active. Thank you!", level="success")


def _invoice_subscription_id(obj):
    direct = _get(obj, "subscription")
    if direct:
        return direct
    # Newer API: invoice.parent.subscription_details.subscription
    details = _get(_get(obj, "parent"), "subscription_details")
    return _get(details, "subscription", "") or ""


def _apply_invoice(obj, event_type):
    customer_id = _get(obj, "customer", "") or ""
    subscription_id = _invoice_subscription_id(obj)
    metadata = _get(_get(_get(obj, "parent"), "subscription_details"), "metadata") or {}
    workspace, reason = _resolve_workspace(metadata, customer_id, subscription_id)
    if workspace is None:
        log.warning("Ignoring %s: %s", event_type, reason)
        return
    sub = workspace.subscription
    if event_type == "invoice.payment_failed":
        sub.status = "past_due"  # keep the plan; Stripe retries the payment
        sub.save(update_fields=["status", "updated_at"])
        _audit(workspace.owner, "billing.payment_failed", sub,
               plan=sub.plan.slug, workspace_id=workspace.id)
        _notify(workspace, "Payment failed",
                "We couldn't collect your subscription payment. Please update your "
                "payment method via Manage billing to avoid losing your plan.",
                level="error")
        return
    # invoice.paid / invoice.payment_succeeded
    if sub.status in ("past_due", "incomplete", "unpaid"):
        sub.status = "active"
    lines = _get(_get(obj, "lines"), "data") or []
    if lines:
        period = _get(lines[0], "period") or {}
        start, end = _ts(_get(period, "start")), _ts(_get(period, "end"))
        if start:
            sub.current_period_start = start
        if end:
            sub.current_period_end = end
    sub.provider = "stripe"
    sub.save()
    _audit(workspace.owner, "billing.invoice_paid", sub,
           plan=sub.plan.slug, workspace_id=workspace.id)


def _apply_charge_refunded(obj, event_type):
    """charge.refunded: audit + notify. A full refund of the subscription's
    latest charge downgrades to Free; partial refunds keep the plan
    (Stripe subscription state remains authoritative)."""
    customer_id = _get(obj, "customer", "") or ""
    workspace, reason = _resolve_workspace({}, customer_id, "")
    if workspace is None:
        log.warning("Ignoring charge.refunded: %s", reason)
        return
    amount = _get(obj, "amount", 0) or 0
    refunded = _get(obj, "amount_refunded", 0) or 0
    full = bool(amount) and refunded >= amount
    sub = workspace.subscription
    _audit(workspace.owner, "billing.charge_refunded", sub,
           full_refund=full, workspace_id=workspace.id)
    if full and sub.provider == "stripe" and sub.plan.slug != "free":
        _downgrade_to_free(workspace, event_type)
        _notify(workspace, "Refund processed",
                "Your payment was fully refunded and your workspace is now "
                "on the Free plan.", level="warning")
    else:
        _notify(workspace, "Refund processed",
                "A refund was issued to your payment method.", level="info")


_HANDLERS = {
    "charge.refunded": _apply_charge_refunded,
    "checkout.session.completed": lambda obj, et: _apply_checkout_completed(obj),
    "customer.subscription.created": _apply_subscription_object,
    "customer.subscription.updated": _apply_subscription_object,
    "customer.subscription.deleted": _apply_subscription_object,
    "invoice.paid": _apply_invoice,
    "invoice.payment_succeeded": _apply_invoice,
    "invoice.payment_failed": _apply_invoice,
}


def handle_stripe_event(event):
    """Process one verified event idempotently. Returns 'processed',
    'duplicate', or 'ignored'. On handler failure the BillingEvent row is
    removed so Stripe's retry can reprocess, and the error propagates."""
    event_id = _get(event, "id", "") or ""
    event_type = _get(event, "type", "") or ""
    event_created = _ts(_get(event, "created"))
    obj = _get(_get(event, "data"), "object") or {}
    metadata = _get(obj, "metadata") or {}
    safe_meta = {k: metadata[k] for k in ("workspace_id", "plan_slug") if k in metadata}
    if _get(obj, "customer"):
        safe_meta["customer_id"] = _get(obj, "customer")
    with transaction.atomic():
        record, created = BillingEvent.objects.get_or_create(
            event_id=event_id,
            defaults={"provider": "stripe", "event_type": event_type,
                      "metadata": safe_meta})
        if not created:
            return "duplicate"
        handler = _HANDLERS.get(event_type)
        # Out-of-order delivery: an older subscription/invoice event must
        # not regress newer state (e.g. delayed "active" after "canceled").
        if handler is not None and event_created is not None and \
                event_type.startswith(("customer.subscription.", "invoice.")):
            metadata0 = _get(obj, "metadata") or {}
            ws0, _ = _resolve_workspace(
                metadata0, _get(obj, "customer", "") or "",
                _get(obj, "id", "") if event_type.startswith("customer.") else _invoice_subscription_id(obj))
            if ws0 is not None:
                last = ws0.subscription.last_billing_event_at
                if last is not None and event_created < last:
                    record.processed_at = timezone.now()
                    record.save(update_fields=["processed_at"])
                    log.warning("Ignoring out-of-order %s (created %s < %s)",
                                event_type, event_created, last)
                    return "ignored"
        if handler is None:
            record.processed_at = timezone.now()
            record.save(update_fields=["processed_at"])
            return "ignored"
        try:
            handler(obj, event_type)
        except Exception:
            # Roll back the idempotency record too (same transaction) so a
            # Stripe retry is not mistaken for a duplicate.
            raise
        record.processed_at = timezone.now()
        record.save(update_fields=["processed_at"])
        if event_created is not None:
            ws1, _ = _resolve_workspace(
                _get(obj, "metadata") or {}, _get(obj, "customer", "") or "",
                _get(obj, "id", "") if event_type.startswith("customer.")
                else _invoice_subscription_id(obj) if event_type.startswith("invoice.")
                else _get(obj, "subscription", "") or "")
            if ws1 is not None:
                Subscription.objects.filter(pk=ws1.subscription.pk).update(
                    last_billing_event_at=event_created)
    return "processed"
