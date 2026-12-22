import os, sys
from pathlib import Path
BASE_DIR = Path(__file__).resolve().parent.parent

def env_bool(name, default=False):
    return os.environ.get(name, str(default)).strip().lower() in {"1","true","yes","on"}

ENVIRONMENT = os.environ.get("ENVIRONMENT", "development").strip().lower()
IS_PRODUCTION = ENVIRONMENT in {"production", "prod"}
SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", "dev-only-change-me-in-production")
# DEBUG never silently defaults on in production.
DEBUG = env_bool("DJANGO_DEBUG", not IS_PRODUCTION)
ALLOWED_HOSTS = [h.strip() for h in os.environ.get("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1").split(",") if h.strip()]
INSTALLED_APPS = [
    "django.contrib.admin","django.contrib.auth","django.contrib.contenttypes",
    "django.contrib.sessions","django.contrib.messages","django.contrib.staticfiles","core",
]
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]
ROOT_URLCONF = "config.urls"
TEMPLATES = [{"BACKEND":"django.template.backends.django.DjangoTemplates","DIRS":[BASE_DIR/"templates"],"APP_DIRS":True,
    "OPTIONS":{"context_processors":["django.template.context_processors.request","django.contrib.auth.context_processors.auth","django.contrib.messages.context_processors.messages"]}}]
WSGI_APPLICATION = "config.wsgi.application"
if os.environ.get("DATABASE_URL"):
    from urllib.parse import urlparse, unquote
    u = urlparse(os.environ["DATABASE_URL"])
    DATABASES = {"default":{"ENGINE":"django.db.backends.postgresql","NAME":u.path.lstrip("/"),
        "USER":unquote(u.username or ""),"PASSWORD":unquote(u.password or ""),
        "HOST":u.hostname or "localhost","PORT":str(u.port or 5432)}}
else:
    DATABASES = {"default":{"ENGINE":"django.db.backends.sqlite3","NAME":os.environ.get("SQLITE_PATH", str(BASE_DIR/"db.sqlite3"))}}
AUTH_PASSWORD_VALIDATORS = [
    {"NAME":"django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME":"django.contrib.auth.password_validation.MinimumLengthValidator","OPTIONS":{"min_length":10}},
    {"NAME":"django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME":"django.contrib.auth.password_validation.NumericPasswordValidator"},
]
LANGUAGE_CODE="en-us"; TIME_ZONE="UTC"; USE_I18N=True; USE_TZ=True
STATIC_URL="static/"; STATIC_ROOT=Path(os.environ.get("STATIC_ROOT", BASE_DIR/"staticfiles"))
# WhiteNoise serves collected static files from the app process itself, so a
# single gunicorn deployment works without a separate static file server.
STORAGES={"default":{"BACKEND":"django.core.files.storage.FileSystemStorage"},
 "staticfiles":{"BACKEND":"whitenoise.storage.CompressedStaticFilesStorage"}}
MEDIA_URL="media/"; MEDIA_ROOT=Path(os.environ.get("MEDIA_ROOT", BASE_DIR/"media"))
if os.environ.get("MEDIA_STORAGE_BACKEND"):
    STORAGES["default"]={"BACKEND":os.environ["MEDIA_STORAGE_BACKEND"]}
DEFAULT_AUTO_FIELD="django.db.models.BigAutoField"
LOGIN_URL="login"; LOGIN_REDIRECT_URL="dashboard"; LOGOUT_REDIRECT_URL="landing"
EMAIL_BACKEND=os.environ.get("EMAIL_BACKEND","django.core.mail.backends.console.EmailBackend")
EMAIL_HOST=os.environ.get("EMAIL_HOST",""); EMAIL_PORT=int(os.environ.get("EMAIL_PORT","587"))
EMAIL_HOST_USER=os.environ.get("EMAIL_HOST_USER",""); EMAIL_HOST_PASSWORD=os.environ.get("EMAIL_HOST_PASSWORD","")
EMAIL_USE_TLS=env_bool("EMAIL_USE_TLS", True)
DEFAULT_FROM_EMAIL=os.environ.get("DEFAULT_FROM_EMAIL","no-reply@example.com")
SITE_URL=os.environ.get("SITE_URL","http://127.0.0.1:8000").rstrip("/")
META_GRAPH_API_VERSION=os.environ.get("META_GRAPH_API_VERSION","v26.0").strip()
# Behind an HTTPS reverse proxy / tunnel (Cloudflare, nginx, platform router):
# set TRUST_PROXY_HEADERS=true and CSRF_TRUSTED_ORIGINS=https://your-domain
if env_bool("TRUST_PROXY_HEADERS", False):
    SECURE_PROXY_SSL_HEADER=("HTTP_X_FORWARDED_PROTO","https")
CSRF_TRUSTED_ORIGINS=[o.strip() for o in os.environ.get("CSRF_TRUSTED_ORIGINS","").split(",") if o.strip()]
SESSION_COOKIE_HTTPONLY=True
SESSION_COOKIE_SECURE=env_bool("SESSION_COOKIE_SECURE", not DEBUG)
CSRF_COOKIE_SECURE=env_bool("CSRF_COOKIE_SECURE", not DEBUG)
SECURE_SSL_REDIRECT=env_bool("SECURE_SSL_REDIRECT", False)
SECURE_HSTS_SECONDS=int(os.environ.get("SECURE_HSTS_SECONDS","0" if DEBUG else "31536000"))
SECURE_CONTENT_TYPE_NOSNIFF=True; X_FRAME_OPTIONS="DENY"
SESSION_COOKIE_AGE=int(os.environ.get("SESSION_COOKIE_AGE", str(60*60*24*14)))
TOKEN_ENCRYPTION_KEY=os.environ.get("TOKEN_ENCRYPTION_KEY","")
TESTING="test" in sys.argv
MOCK_PUBLISHING=env_bool("MOCK_PUBLISHING", DEBUG)
BILLING_DEV_MODE=env_bool("BILLING_DEV_MODE", DEBUG)
# Stripe billing. All secrets come from the environment; with no secret key
# the app runs in manual mode and billing honestly reports "not configured".
STRIPE_SECRET_KEY=os.environ.get("STRIPE_SECRET_KEY","")
STRIPE_PUBLISHABLE_KEY=os.environ.get("STRIPE_PUBLISHABLE_KEY","")
# BILLING_WEBHOOK_SECRET kept as a legacy fallback name.
STRIPE_WEBHOOK_SECRET=os.environ.get("STRIPE_WEBHOOK_SECRET","") or os.environ.get("BILLING_WEBHOOK_SECRET","")
STRIPE_PRICE_STARTER=os.environ.get("STRIPE_PRICE_STARTER","")
STRIPE_PRICE_PROFESSIONAL=os.environ.get("STRIPE_PRICE_PROFESSIONAL","")
# "stripe" | "manual"; empty = stripe when a secret key is set, else manual.
BILLING_PROVIDER=os.environ.get("BILLING_PROVIDER","").strip().lower()
MAX_UPLOAD_BYTES=int(os.environ.get("MAX_UPLOAD_BYTES", str(500*1024*1024)))
# Upload guardrails (also set client_max_body_size / equivalent at the
# reverse proxy — see docs/operations.md). Files stream to disk, not RAM.
DATA_UPLOAD_MAX_MEMORY_SIZE=int(os.environ.get("DATA_UPLOAD_MAX_MEMORY_SIZE", str(10*1024*1024)))
FILE_UPLOAD_MAX_MEMORY_SIZE=int(os.environ.get("FILE_UPLOAD_MAX_MEMORY_SIZE", str(10*1024*1024)))
DATA_UPLOAD_MAX_NUMBER_FIELDS=1000
PUBLISH_LEASE_SECONDS=int(os.environ.get("PUBLISH_LEASE_SECONDS", "900"))
MAX_STATUS_CHECKS=int(os.environ.get("MAX_STATUS_CHECKS", "60"))
PUBLIC_MEDIA_BASE_URL=os.environ.get("PUBLIC_MEDIA_BASE_URL","").rstrip("/")
# Public legal pages (/privacy/, /terms/, /data-deletion/) — set real values
# before submitting for Meta/TikTok app review.
SUPPORT_EMAIL=os.environ.get("SUPPORT_EMAIL","support@example.com")
LEGAL_ENTITY_NAME=os.environ.get("LEGAL_ENTITY_NAME","PostQueue")
CACHES={"default":{"BACKEND":"django.core.cache.backends.locmem.LocMemCache"}}
class _JsonFormatter:
    """Structured JSON logs when LOG_FORMAT=json (one object per line)."""
    def format(self, record):
        import json as _json, logging as _logging
        payload={"ts":_logging.Formatter().formatTime(record),
                 "level":record.levelname,"logger":record.name,
                 "message":record.getMessage()}
        if record.exc_info:
            payload["exc"]=_logging.Formatter().formatException(record.exc_info)
        return _json.dumps(payload)
import logging as _logging_module
_logging_module.setLogRecordFactory(_logging_module.getLogRecordFactory())
LOGGING={"version":1,"disable_existing_loggers":False,
 "formatters":{"json":{"()":"config.settings._JsonFormatter"},
               "plain":{"format":"%(asctime)s %(levelname)s %(name)s %(message)s"}},
 "handlers":{"console":{"class":"logging.StreamHandler",
             "formatter":"json" if os.environ.get("LOG_FORMAT","").lower()=="json" else "plain"}},
 "loggers":{"core":{"handlers":["console"],"level":os.environ.get("LOG_LEVEL","INFO"),"propagate":False},
            "django.request":{"handlers":["console"],"level":"WARNING","propagate":False}}}

# ---- Production startup gate -------------------------------------------------
# With ENVIRONMENT=production, refuse to boot on unsafe/absent critical
# config instead of failing later (or worse, running insecurely). The same
# rules are reported as Django system checks (core/checks.py) for
# `manage.py check --deploy` in any environment.
if IS_PRODUCTION and "test" not in sys.argv:
    _problems=[]
    if DEBUG: _problems.append("DJANGO_DEBUG must be false")
    if SECRET_KEY in ("", "dev-only-change-me-in-production") or len(SECRET_KEY)<32:
        _problems.append("DJANGO_SECRET_KEY missing/default/too short")
    if not ALLOWED_HOSTS or "*" in ALLOWED_HOSTS:
        _problems.append("DJANGO_ALLOWED_HOSTS must list real hostnames (no '*')")
    if not TOKEN_ENCRYPTION_KEY:
        _problems.append("TOKEN_ENCRYPTION_KEY (dedicated Fernet key) is required")
    if not SITE_URL.startswith("https://"):
        _problems.append("SITE_URL must start with https://")
    if not os.environ.get("DATABASE_URL"):
        _problems.append("DATABASE_URL must be explicitly configured for production")
    if EMAIL_BACKEND == "django.core.mail.backends.console.EmailBackend" or not EMAIL_HOST:
        _problems.append("Production email delivery must use a configured SMTP or provider backend")
    if not DEFAULT_FROM_EMAIL or DEFAULT_FROM_EMAIL.endswith("@example.com"):
        _problems.append("DEFAULT_FROM_EMAIL must be a real sender address")
    if "postgresql" not in DATABASES["default"]["ENGINE"]:
        _problems.append("DATABASE_URL must point at PostgreSQL")
    if MOCK_PUBLISHING: _problems.append("MOCK_PUBLISHING must be false")
    if BILLING_DEV_MODE: _problems.append("BILLING_DEV_MODE must be false")
    if STRIPE_SECRET_KEY and not STRIPE_WEBHOOK_SECRET:
        _problems.append("STRIPE_WEBHOOK_SECRET required when Stripe is configured")
    if _problems:
        from django.core.exceptions import ImproperlyConfigured
        raise ImproperlyConfigured(
            "Refusing to start in production: " + "; ".join(_problems))
