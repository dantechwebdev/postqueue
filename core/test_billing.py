"""Stripe billing tests. The stripe SDK is fully mocked — no network."""
import json
from io import StringIO
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from django.urls import reverse

from .models import AuditLog, BillingEvent, Plan
from .services import ensure_plans, ensure_workspace

User = get_user_model()

STRIPE_SETTINGS = dict(
    STRIPE_SECRET_KEY="sk_test_fake", STRIPE_WEBHOOK_SECRET="whsec_fake",
    STRIPE_PUBLISHABLE_KEY="pk_test_fake", BILLING_PROVIDER="stripe",
    BILLING_DEV_MODE=False, SITE_URL="https://postqueue.example.com")


def make_user(username="buyer", plan="free"):
    ensure_plans()
    user = User.objects.create_user(username=username, email=f"{username}@example.com",
                                    password="Str0ngPass!234")
    ws = ensure_workspace(user)
    ws.subscription.plan = Plan.objects.get(slug=plan)
    ws.subscription.save()
    return user, ws


def fake_stripe():
    fake = MagicMock()
    fake.Customer.create.return_value = {"id": "cus_123"}
    fake.checkout.Session.create.return_value = {
        "id": "cs_123", "url": "https://checkout.stripe.com/c/pay/cs_123"}
    fake.billing_portal.Session.create.return_value = {
        "id": "bps_123", "url": "https://billing.stripe.com/p/session/bps_123"}
    return fake


@override_settings(**STRIPE_SETTINGS)
class CheckoutTests(TestCase):
    def setUp(self):
        self.user, self.ws = make_user()
        Plan.objects.filter(slug="starter").update(stripe_price_id="price_starter_1")
        Plan.objects.filter(slug="professional").update(stripe_price_id="price_pro_1")
        self.client.force_login(self.user)

    def test_checkout_redirects_to_stripe_with_server_side_price(self):
        fake = fake_stripe()
        with patch("core.billing.stripe", fake):
            # Client tries to smuggle its own price/amount: must be ignored.
            resp = self.client.post(reverse("billing_checkout", args=["starter"]),
                                    {"price": "price_evil", "amount": "1"})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.url, "https://checkout.stripe.com/c/pay/cs_123")
        kwargs = fake.checkout.Session.create.call_args.kwargs
        self.assertEqual(kwargs["mode"], "subscription")
        self.assertEqual(kwargs["line_items"], [{"price": "price_starter_1", "quantity": 1}])
        self.assertEqual(kwargs["client_reference_id"], str(self.ws.id))
        self.assertEqual(kwargs["metadata"],
                         {"workspace_id": str(self.ws.id), "plan_slug": "starter"})
        self.assertEqual(kwargs["subscription_data"]["metadata"], kwargs["metadata"])
        self.assertTrue(kwargs["allow_promotion_codes"])
        self.assertIn("/billing/success/", kwargs["success_url"])
        self.assertIn("/billing/cancel/", kwargs["cancel_url"])
        # Customer created once with workspace metadata + idempotency key, persisted.
        cust_kwargs = fake.Customer.create.call_args.kwargs
        self.assertEqual(cust_kwargs["metadata"]["workspace_id"], str(self.ws.id))
        self.assertIn("idempotency_key", cust_kwargs)
        self.ws.subscription.refresh_from_db()
        self.assertEqual(self.ws.subscription.provider_customer_id, "cus_123")
        # Plan is NOT granted by starting checkout.
        self.assertEqual(self.ws.subscription.plan.slug, "free")
        self.assertTrue(AuditLog.objects.filter(action="billing.checkout_started").exists())

    def test_env_price_override_wins_over_db(self):
        fake = fake_stripe()
        with override_settings(STRIPE_PRICE_STARTER="price_from_env"), \
                patch("core.billing.stripe", fake):
            self.client.post(reverse("billing_checkout", args=["starter"]))
        kwargs = fake.checkout.Session.create.call_args.kwargs
        self.assertEqual(kwargs["line_items"][0]["price"], "price_from_env")

    @override_settings(STRIPE_SECRET_KEY="", BILLING_PROVIDER="")
    def test_checkout_unconfigured_fails_honestly(self):
        fake = fake_stripe()
        with patch("core.billing.stripe", fake):
            resp = self.client.post(reverse("billing_checkout", args=["starter"]),
                                    follow=True)
        self.assertContains(resp, "not configured")
        fake.checkout.Session.create.assert_not_called()
        self.ws.subscription.refresh_from_db()
        self.assertEqual(self.ws.subscription.plan.slug, "free")

    def test_free_plan_checkout_rejected(self):
        fake = fake_stripe()
        with patch("core.billing.stripe", fake):
            resp = self.client.post(reverse("billing_checkout", args=["free"]), follow=True)
        self.assertContains(resp, "does not need checkout")
        fake.checkout.Session.create.assert_not_called()

    def test_existing_active_subscription_goes_to_portal_not_second_checkout(self):
        sub = self.ws.subscription
        sub.plan = Plan.objects.get(slug="starter"); sub.provider = "stripe"
        sub.provider_customer_id = "cus_123"; sub.provider_subscription_id = "sub_123"
        sub.status = "active"; sub.save()
        fake = fake_stripe()
        with patch("core.billing.stripe", fake):
            resp = self.client.post(reverse("billing_checkout", args=["professional"]))
        fake.checkout.Session.create.assert_not_called()
        fake.billing_portal.Session.create.assert_called_once()
        self.assertEqual(resp.url, "https://billing.stripe.com/p/session/bps_123")

    def test_portal_redirect(self):
        self.ws.subscription.provider_customer_id = "cus_123"
        self.ws.subscription.save()
        fake = fake_stripe()
        with patch("core.billing.stripe", fake):
            resp = self.client.post(reverse("billing_portal"))
        self.assertEqual(resp.url, "https://billing.stripe.com/p/session/bps_123")
        kwargs = fake.billing_portal.Session.create.call_args.kwargs
        self.assertEqual(kwargs["customer"], "cus_123")
        self.assertTrue(kwargs["return_url"].endswith("/billing/"))

    def test_portal_without_customer_fails_honestly(self):
        fake = fake_stripe()
        with patch("core.billing.stripe", fake):
            resp = self.client.post(reverse("billing_portal"), follow=True)
        self.assertContains(resp, "No Stripe customer")
        fake.billing_portal.Session.create.assert_not_called()

    def test_success_redirect_alone_does_not_change_plan(self):
        resp = self.client.get(reverse("billing_success"),
                               {"session_id": "cs_123"}, follow=True)
        self.assertContains(resp, "being confirmed")
        self.ws.subscription.refresh_from_db()
        self.assertEqual(self.ws.subscription.plan.slug, "free")

    def test_billing_page_shows_subscribe_and_not_configured_states(self):
        resp = self.client.get(reverse("billing"))
        self.assertContains(resp, "Subscribe to Starter")
        with override_settings(STRIPE_SECRET_KEY=""):
            resp = self.client.get(reverse("billing"))
        self.assertContains(resp, "Stripe is not configured yet")


@override_settings(**STRIPE_SETTINGS)
class WebhookTests(TestCase):
    def setUp(self):
        self.user, self.ws = make_user()
        Plan.objects.filter(slug="starter").update(stripe_price_id="price_starter_1")
        Plan.objects.filter(slug="professional").update(stripe_price_id="price_pro_1")

    def post_event(self, event, fake=None):
        fake = fake or fake_stripe()
        fake.Webhook.construct_event.return_value = event
        with patch("core.billing.stripe", fake):
            return self.client.post(reverse("billing_webhook"),
                                    data=json.dumps(event),
                                    content_type="application/json",
                                    HTTP_STRIPE_SIGNATURE="t=1,v1=fake")

    def checkout_event(self, event_id="evt_1"):
        return {"id": event_id, "type": "checkout.session.completed",
                "data": {"object": {
                    "id": "cs_123", "customer": "cus_123", "subscription": "sub_123",
                    "client_reference_id": str(self.ws.id), "payment_status": "paid",
                    "metadata": {"workspace_id": str(self.ws.id), "plan_slug": "starter"}}}}

    def test_checkout_completed_activates_plan(self):
        resp = self.post_event(self.checkout_event())
        self.assertEqual(resp.status_code, 200)
        sub = self.ws.subscription; sub.refresh_from_db()
        self.assertEqual(sub.plan.slug, "starter")
        self.assertEqual(sub.status, "active")
        self.assertEqual(sub.provider, "stripe")
        self.assertEqual(sub.provider_customer_id, "cus_123")
        self.assertEqual(sub.provider_subscription_id, "sub_123")
        self.assertTrue(BillingEvent.objects.filter(event_id="evt_1").exists())

    def test_subscription_updated_changes_plan_period_and_cancel_flag(self):
        self.post_event(self.checkout_event())
        event = {"id": "evt_2", "type": "customer.subscription.updated",
                 "data": {"object": {
                     "id": "sub_123", "customer": "cus_123", "status": "active",
                     "cancel_at_period_end": True,
                     "metadata": {"workspace_id": str(self.ws.id)},
                     # Newer API: period lives on the subscription item.
                     "items": {"data": [{
                         "price": {"id": "price_pro_1"},
                         "current_period_start": 1767225600,   # 2026-01-01 UTC
                         "current_period_end": 1769904000}]}}}}  # 2026-02-01 UTC
        resp = self.post_event(event)
        self.assertEqual(resp.status_code, 200)
        sub = self.ws.subscription; sub.refresh_from_db()
        self.assertEqual(sub.plan.slug, "professional")
        self.assertTrue(sub.cancel_at_period_end)
        self.assertEqual(sub.current_period_end.year, 2026)
        self.assertEqual(sub.current_period_end.month, 2)

    def test_subscription_deleted_downgrades_to_free(self):
        self.post_event(self.checkout_event())
        event = {"id": "evt_3", "type": "customer.subscription.deleted",
                 "data": {"object": {
                     "id": "sub_123", "customer": "cus_123", "status": "canceled",
                     "metadata": {"workspace_id": str(self.ws.id)}}}}
        self.assertEqual(self.post_event(event).status_code, 200)
        sub = self.ws.subscription; sub.refresh_from_db()
        self.assertEqual(sub.plan.slug, "free")
        self.assertEqual(sub.status, "canceled")
        self.assertEqual(sub.provider_subscription_id, "")

    def test_invoice_payment_failed_sets_past_due_keeps_plan(self):
        self.post_event(self.checkout_event())
        event = {"id": "evt_4", "type": "invoice.payment_failed",
                 "data": {"object": {"id": "in_1", "customer": "cus_123",
                                     "subscription": "sub_123"}}}
        self.assertEqual(self.post_event(event).status_code, 200)
        sub = self.ws.subscription; sub.refresh_from_db()
        self.assertEqual(sub.status, "past_due")
        self.assertEqual(sub.plan.slug, "starter")
        self.assertTrue(AuditLog.objects.filter(action="billing.payment_failed").exists())

    def test_invoice_paid_restores_active(self):
        self.post_event(self.checkout_event())
        sub = self.ws.subscription; sub.refresh_from_db()
        sub.status = "past_due"; sub.save(update_fields=["status"])
        event = {"id": "evt_5", "type": "invoice.paid",
                 "data": {"object": {"id": "in_2", "customer": "cus_123",
                                     "subscription": "sub_123",
                                     "lines": {"data": [{"period": {
                                         "start": 1767225600, "end": 1769904000}}]}}}}
        self.assertEqual(self.post_event(event).status_code, 200)
        sub.refresh_from_db()
        self.assertEqual(sub.status, "active")
        self.assertEqual(sub.current_period_end.month, 2)

    def test_duplicate_event_is_idempotent(self):
        self.assertEqual(self.post_event(self.checkout_event()).status_code, 200)
        # Simulate a later downgrade, then Stripe redelivers the same event:
        # it must not re-activate the plan.
        sub = self.ws.subscription; sub.refresh_from_db()
        sub.plan = Plan.objects.get(slug="free"); sub.status = "canceled"
        sub.save(update_fields=["plan", "status"])
        resp = self.post_event(self.checkout_event())
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["result"], "duplicate")
        sub.refresh_from_db()
        self.assertEqual(sub.plan.slug, "free")
        self.assertEqual(BillingEvent.objects.filter(event_id="evt_1").count(), 1)

    def test_customer_mismatch_is_ignored(self):
        self.ws.subscription.provider_customer_id = "cus_real"
        self.ws.subscription.save()
        event = self.checkout_event("evt_mismatch")  # customer cus_123 != cus_real
        self.assertEqual(self.post_event(event).status_code, 200)
        self.ws.subscription.refresh_from_db()
        self.assertEqual(self.ws.subscription.plan.slug, "free")

    def test_invalid_signature_400(self):
        fake = fake_stripe()
        fake.Webhook.construct_event.side_effect = ValueError("bad signature")
        with patch("core.billing.stripe", fake):
            resp = self.client.post(reverse("billing_webhook"), data="{}",
                                    content_type="application/json",
                                    HTTP_STRIPE_SIGNATURE="t=1,v1=bad")
        self.assertEqual(resp.status_code, 400)

    @override_settings(STRIPE_WEBHOOK_SECRET="")
    def test_webhook_unconfigured_501(self):
        resp = self.client.post(reverse("billing_webhook"), data="{}",
                                content_type="application/json")
        self.assertEqual(resp.status_code, 501)


class SetupStripeCommandTests(TestCase):
    def setUp(self):
        ensure_plans()

    @override_settings(STRIPE_SECRET_KEY="")
    def test_refuses_without_secret_key(self):
        with self.assertRaises(CommandError):
            call_command("setup_stripe", stdout=StringIO())

    @override_settings(STRIPE_SECRET_KEY="sk_test_fake")
    def test_dry_run_writes_nothing(self):
        fake = fake_stripe()
        fake.Price.list.return_value = {"data": []}
        out = StringIO()
        with patch("core.billing.stripe", fake):
            call_command("setup_stripe", "--dry-run", stdout=out)
        fake.Price.create.assert_not_called()
        fake.Product.create.assert_not_called()
        self.assertIn("would create", out.getvalue())
        self.assertEqual(Plan.objects.get(slug="starter").stripe_price_id, "")

    @override_settings(STRIPE_SECRET_KEY="sk_test_fake")
    def test_creates_then_reuses_prices(self):
        fake = fake_stripe()
        fake.Price.list.return_value = {"data": []}
        fake.Product.list.return_value = {"data": []}
        fake.Product.create.side_effect = lambda **kw: {"id": "prod_" + kw["metadata"]["postqueue_plan"]}
        fake.Price.create.side_effect = lambda **kw: {"id": "price_" + kw["lookup_key"]}
        with patch("core.billing.stripe", fake):
            call_command("setup_stripe", stdout=StringIO())
        self.assertEqual(Plan.objects.get(slug="starter").stripe_price_id,
                         "price_postqueue_starter_monthly")
        self.assertEqual(Plan.objects.get(slug="professional").stripe_price_id,
                         "price_postqueue_professional_monthly")
        starter_call = fake.Price.create.call_args_list[0].kwargs
        self.assertEqual(starter_call["unit_amount"], 1200)
        self.assertEqual(starter_call["recurring"], {"interval": "month"})
        # Second run finds prices by lookup_key and creates nothing new.
        fake2 = fake_stripe()
        fake2.Price.list.side_effect = lambda lookup_keys, **kw: {"data": [{
            "id": "price_" + lookup_keys[0],
            "unit_amount": 1200 if "starter" in lookup_keys[0] else 2900,
            "currency": "usd"}]}
        with patch("core.billing.stripe", fake2):
            call_command("setup_stripe", stdout=StringIO())
        fake2.Price.create.assert_not_called()
        fake2.Product.create.assert_not_called()
