"""Django system checks for production safety.

Errors (postqueue.E*) fail `manage.py check --deploy` and, when
ENVIRONMENT=production, also fail startup via settings validation.
Warnings flag risky-but-runnable configuration.
"""
import os
from django.conf import settings
from django.core.checks import Error, Warning, register, Tags


def _is_production():
    return getattr(settings, "ENVIRONMENT", "") in ("production", "prod")


@register(Tags.security, deploy=True)
def production_config_checks(app_configs, **kwargs):
    issues = []
    prod = _is_production()
    level = Error if prod else Warning

    def add(id_, msg, hint=""):
        issues.append(level(msg, hint=hint, id=f"postqueue.{id_}"))

    if prod and settings.DEBUG:
        add("E001", "DEBUG is enabled in production.",
            "Set DJANGO_DEBUG=false.")
    if settings.SECRET_KEY in ("", "dev-only-change-me-in-production") or \
            len(settings.SECRET_KEY) < 32:
        add("E002", "DJANGO_SECRET_KEY is missing, default, or too short.",
            "Set a long random DJANGO_SECRET_KEY in the environment.")
    if not settings.ALLOWED_HOSTS or "*" in settings.ALLOWED_HOSTS:
        add("E003", "DJANGO_ALLOWED_HOSTS is empty or contains '*'.",
            "List your real hostnames, e.g. app.example.com.")
    key = getattr(settings, "TOKEN_ENCRYPTION_KEY", "")
    if not key:
        add("E004", "TOKEN_ENCRYPTION_KEY is not set; OAuth tokens would use "
                    "a SECRET_KEY-derived key.",
            "Generate a dedicated Fernet key and set TOKEN_ENCRYPTION_KEY.")
    else:
        try:
            from cryptography.fernet import Fernet
            Fernet(key.encode())
        except Exception:
            issues.append(Error("TOKEN_ENCRYPTION_KEY is not a valid Fernet key.",
                                id="postqueue.E005"))
    if prod:
        if not settings.SITE_URL.startswith("https://"):
            add("E006", "SITE_URL must be https:// in production.",
                "OAuth redirects, Stripe returns and legal URLs derive from it.")
        if "postgresql" not in settings.DATABASES["default"]["ENGINE"]:
            add("E007", "Production database is not PostgreSQL.",
                "Set DATABASE_URL to your managed Postgres instance.")
        if settings.MOCK_PUBLISHING:
            add("E008", "MOCK_PUBLISHING is enabled in production.",
                "Mock publishing must never run in production.")
        if settings.BILLING_DEV_MODE:
            add("E009", "BILLING_DEV_MODE is enabled in production.",
                "Dev plan switching bypasses payment.")
        if not settings.SECURE_SSL_REDIRECT and \
                not os.environ.get("TRUST_PROXY_HEADERS"):
            issues.append(Warning(
                "SECURE_SSL_REDIRECT is off and no trusted proxy is declared; "
                "ensure HTTPS is enforced at the edge.",
                id="postqueue.W010"))
        if not settings.SESSION_COOKIE_SECURE or not settings.CSRF_COOKIE_SECURE:
            add("E011", "Session/CSRF cookies are not Secure in production.")
    # Billing: live keys require a webhook secret, and vice versa.
    if settings.STRIPE_SECRET_KEY and not settings.STRIPE_WEBHOOK_SECRET:
        add("E012", "STRIPE_SECRET_KEY is set but STRIPE_WEBHOOK_SECRET is not; "
                    "entitlements could never be confirmed.",
            "Configure the Stripe webhook endpoint and set its secret.")
    if settings.STRIPE_WEBHOOK_SECRET and not settings.STRIPE_SECRET_KEY:
        issues.append(Warning("STRIPE_WEBHOOK_SECRET set without STRIPE_SECRET_KEY.",
                              id="postqueue.W013"))
    # Platform credentials must come in pairs.
    for platform in ("TIKTOK", "FACEBOOK", "INSTAGRAM", "YOUTUBE", "X", "LINKEDIN"):
        cid = os.environ.get(f"{platform}_CLIENT_ID", "")
        secret = os.environ.get(f"{platform}_CLIENT_SECRET", "")
        if bool(cid) != bool(secret):
            issues.append(Error(
                f"{platform}_CLIENT_ID/SECRET are only partially configured.",
                id="postqueue.E014"))
    if getattr(settings, "SUPPORT_EMAIL", "") == "support@example.com" and prod:
        issues.append(Warning("SUPPORT_EMAIL is still the placeholder; "
                              "app reviewers will reject it.",
                              id="postqueue.W015"))
    return issues
