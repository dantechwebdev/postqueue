"""Idempotently create Stripe Products/Prices for the paid plans.

Usage:
    STRIPE_SECRET_KEY=sk_test_... python manage.py setup_stripe [--dry-run]

Prices are found/created by lookup_key (postqueue_<slug>_monthly) from
Plan.price_cents (USD, monthly) and the resulting price id is stored on
Plan.stripe_price_id. Re-running is safe. Refuses to run without a secret
key, and warns loudly in live mode.
"""
from django.core.management.base import BaseCommand, CommandError

from core import billing
from core.models import Plan
from core.services import ensure_plans


def _get(obj, key, default=None):
    return billing._get(obj, key, default)


class Command(BaseCommand):
    help = "Create/find Stripe products and monthly prices for paid plans (idempotent)."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true",
                            help="Show what would happen; write nothing to Stripe or the DB.")

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        key = billing.stripe_secret_key()
        if not key:
            raise CommandError(
                "STRIPE_SECRET_KEY is not set. Refusing to run: set a Stripe "
                "secret key in the environment first (use a test key, sk_test_..., "
                "until you are ready to go live).")
        if key.startswith("sk_live_"):
            self.stdout.write(self.style.WARNING(
                "WARNING: STRIPE_SECRET_KEY is a LIVE key (sk_live_...). "
                "Products/prices will be created in your live Stripe account."))
        elif key.startswith("sk_test_"):
            self.stdout.write("Using Stripe TEST mode key (sk_test_...).")
        else:
            self.stdout.write(self.style.WARNING(
                "WARNING: STRIPE_SECRET_KEY does not look like sk_test_/sk_live_; proceeding."))
        if dry_run:
            self.stdout.write("Dry run: no changes will be made.")

        ensure_plans()
        client = billing._client()
        for plan in Plan.objects.filter(is_active=True, price_cents__gt=0).order_by("sort_order"):
            lookup_key = f"postqueue_{plan.slug}_monthly"
            existing = client.Price.list(lookup_keys=[lookup_key], active=True, limit=1)
            prices = _get(existing, "data") or []
            price = prices[0] if prices else None
            if price and _get(price, "unit_amount") == plan.price_cents \
                    and (_get(price, "currency") or "usd") == "usd":
                self.stdout.write(
                    f"{plan.name}: found existing price {_get(price, 'id')} "
                    f"({lookup_key}, {plan.price_cents} cents/mo).")
                if not dry_run and plan.stripe_price_id != _get(price, "id"):
                    plan.stripe_price_id = _get(price, "id")
                    plan.save(update_fields=["stripe_price_id"])
                continue
            if price:
                self.stdout.write(self.style.WARNING(
                    f"{plan.name}: existing price for {lookup_key} is "
                    f"{_get(price, 'unit_amount')} {_get(price, 'currency')}, but the plan is "
                    f"{plan.price_cents} usd — a new price will be created and the "
                    "lookup key transferred (existing subscribers keep their old price)."))
            if dry_run:
                self.stdout.write(
                    f"{plan.name}: would create product + price {plan.price_cents} "
                    f"usd/month with lookup_key {lookup_key}.")
                continue
            product = self._find_or_create_product(client, plan)
            params = dict(product=_get(product, "id"), unit_amount=plan.price_cents,
                          currency="usd", recurring={"interval": "month"},
                          lookup_key=lookup_key,
                          metadata={"postqueue_plan": plan.slug})
            if price:  # amount changed: move the lookup key to the new price
                params["transfer_lookup_key"] = True
            new_price = client.Price.create(**params)
            plan.stripe_price_id = _get(new_price, "id")
            plan.save(update_fields=["stripe_price_id"])
            self.stdout.write(self.style.SUCCESS(
                f"{plan.name}: created price {plan.stripe_price_id} ({lookup_key})."))
        self.stdout.write("Done." + (" (dry run — nothing changed)" if dry_run else ""))

    def _find_or_create_product(self, client, plan):
        products = client.Product.list(active=True, limit=100)
        for product in _get(products, "data") or []:
            metadata = _get(product, "metadata") or {}
            if metadata.get("postqueue_plan") == plan.slug:
                return product
        return client.Product.create(
            name=f"PostQueue {plan.name}",
            description=f"PostQueue {plan.name} plan (monthly).",
            metadata={"postqueue_plan": plan.slug})
