"""Settings for Shift OS.

SQLite remains the zero-config default for local development, but production
posture is the default posture: DEBUG is off and SECRET_KEY is required unless
explicitly running in development. Set DATABASE_URL to a PostgreSQL URL for any
environment where concurrency matters -- see NOTE on row locking below.
"""
from __future__ import annotations

import os
from pathlib import Path

import environ
from django.core.exceptions import ImproperlyConfigured

BASE_DIR = Path(__file__).resolve().parent.parent

RUNNING_TESTS = bool(os.environ.get("PYTEST_VERSION") or os.environ.get("PYTEST_CURRENT_TEST"))

env = environ.Env(
    DEBUG=(bool, False),
    ALLOWED_HOSTS=(list, []),
    CSRF_TRUSTED_ORIGINS=(list, []),
    SECURE_SSL_REDIRECT=(bool, True),
    SECURE_HSTS_SECONDS=(int, 60 * 60 * 24 * 365),
    CELERY_TASK_ALWAYS_EAGER=(bool, False),
    EVIDENCE_MAX_BYTES=(int, 10 * 1024 * 1024),
    EMAIL_PORT=(int, 587),
    EMAIL_USE_TLS=(bool, True),
)
environ.Env.read_env(BASE_DIR / ".env")

DJANGO_ENV = env("DJANGO_ENV", default="development" if RUNNING_TESTS else "production")
IS_DEV = DJANGO_ENV == "development"
DEBUG = env("DEBUG")

if DEBUG and not IS_DEV:
    raise ImproperlyConfigured(
        "DEBUG=True requires DJANGO_ENV=development. Refusing to boot a debug "
        "server in a non-development environment."
    )

# A generated fallback is tolerable only in development; production must supply
# a real key rather than silently signing sessions with a public constant.
if IS_DEV:
    SECRET_KEY = env("SECRET_KEY", default="dev-only-insecure-" + "x" * 40)
else:
    SECRET_KEY = env("SECRET_KEY")

ALLOWED_HOSTS = env("ALLOWED_HOSTS") or (["127.0.0.1", "localhost"] if IS_DEV else [])

def _origin_for_host(host: str) -> str | None:
    """Turn an ALLOWED_HOSTS entry into a valid CSRF origin, or None.

    ALLOWED_HOSTS uses a leading dot for subdomain wildcards; CSRF_TRUSTED_ORIGINS
    wants an explicit scheme and `*`. Formatting the host verbatim produced
    "https://.example.com", which is not a valid origin and silently matches
    nothing -- so the setting appeared present while doing nothing.
    """
    if host in ("127.0.0.1", "localhost"):
        return None
    if host == "*":
        return None  # Cannot be expressed as a trusted origin; must be explicit.
    if host.startswith("."):
        return f"https://*{host}"
    return f"https://{host}"


# Required for cross-origin POSTs once TLS terminates at a proxy: Django 4+
# checks Origin against this list, so every form 403s without it.
CSRF_TRUSTED_ORIGINS = env("CSRF_TRUSTED_ORIGINS", default=[]) or [
    origin for origin in (_origin_for_host(h) for h in ALLOWED_HOSTS) if origin
]

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "rest_framework",
    "drf_spectacular",
    "django_htmx",
    "shifts.apps.ShiftsConfig",
]

MIDDLEWARE = [
    "shifts.middleware.RequestIDMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "shifts.middleware.SecurityHeadersMiddleware",
    "django_htmx.middleware.HtmxMiddleware",
]

# Content Security Policy. Scripts are all vendored to /static (script-src
# 'self', no inline scripts anywhere — verified), so XSS via injected <script>
# is blocked outright; 'unsafe-inline' is granted only to styles because a few
# templates use inline style="width:..%" for progress bars. frame-ancestors
# 'none' and form-action 'self' are hard anti-clickjacking / exfiltration wins.
CONTENT_SECURITY_POLICY = (
    "default-src 'self'; "
    "img-src 'self' data:; "
    "style-src 'self' 'unsafe-inline'; "
    "script-src 'self'; "
    "connect-src 'self'; "
    "base-uri 'self'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": BASE_DIR / "db.sqlite3",
    }
}

if env("DATABASE_URL", default="").startswith("postgres"):
    import dj_database_url

    DATABASES["default"] = dj_database_url.parse(
        env("DATABASE_URL"), conn_max_age=600, conn_health_checks=True
    )

# NOTE: SQLite has no row-level locking, so every service-layer
# select_for_update() is a silent no-op there. Concurrent shift/task writes are
# only serialised on PostgreSQL. See shifts/services.py::locked.
DB_SUPPORTS_ROW_LOCKING = DATABASES["default"]["ENGINE"].endswith("postgresql")

if not IS_DEV and not RUNNING_TESTS and not DB_SUPPORTS_ROW_LOCKING:
    raise ImproperlyConfigured(
        "PostgreSQL is required in production (set DATABASE_URL). "
        "SQLite silently no-ops select_for_update() under concurrency."
    )

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATICFILES_DIRS = []
STATIC_ROOT = BASE_DIR / "staticfiles"
MEDIA_URL = "media/"
MEDIA_ROOT = BASE_DIR / "media"

STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"},
}
# Evidence/export blobs must survive dyno/container replacement. Production
# requires an explicit acknowledgement that MEDIA_ROOT is a durable shared
# volume (or that an object-store backend has been wired into STORAGES).
MEDIA_DURABLE = env.bool("MEDIA_DURABLE", default=IS_DEV or RUNNING_TESTS)
if not MEDIA_DURABLE and not IS_DEV and not RUNNING_TESTS:
    raise ImproperlyConfigured(
        "Set MEDIA_DURABLE=1 after mounting durable shared storage at MEDIA_ROOT "
        "(NFS/EBS/persistent volume) or wiring an object-store backend into "
        "STORAGES['default']. Local disk is not durable across deploys."
    )

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
LOGIN_URL = "login"
LOGIN_REDIRECT_URL = "shift_dashboard"
LOGOUT_REDIRECT_URL = "login"

# --- Security posture -------------------------------------------------------
SESSION_COOKIE_SECURE = not IS_DEV
CSRF_COOKIE_SECURE = not IS_DEV
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
CSRF_COOKIE_SAMESITE = "Lax"
# Shared floor tablets: expire idle sessions after 12h; close on browser exit is
# too aggressive for a shift that spans a logout, so age is the control.
SESSION_COOKIE_AGE = int(env("SESSION_COOKIE_AGE", default=12 * 60 * 60))
# Password-reset links are single-use; keep the window short for shared devices.
PASSWORD_RESET_TIMEOUT = int(env("PASSWORD_RESET_TIMEOUT", default=60 * 60))
SECURE_SSL_REDIRECT = env("SECURE_SSL_REDIRECT") and not IS_DEV
SECURE_HSTS_SECONDS = 0 if IS_DEV else env("SECURE_HSTS_SECONDS")
SECURE_HSTS_INCLUDE_SUBDOMAINS = not IS_DEV
SECURE_HSTS_PRELOAD = not IS_DEV
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_REFERRER_POLICY = "same-origin"
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
X_FRAME_OPTIONS = "DENY"

# Evidence uploads are the only large bodies we accept; cap them well below the
# default 2.5MB in-memory threshold's cousin so a tablet cannot OOM a worker.
EVIDENCE_MAX_BYTES = env("EVIDENCE_MAX_BYTES")
# HEIF requires pillow-heif (see shifts/evidence.py); it is a hard dependency
# because HEIC is what an iPhone camera produces by default.
EVIDENCE_ALLOWED_IMAGE_FORMATS = {"JPEG", "PNG", "HEIF", "WEBP"}
# Guards against decompression bombs: a small file declaring a huge canvas.
EVIDENCE_MAX_PIXELS = env("EVIDENCE_MAX_PIXELS", default=50_000_000)
DATA_UPLOAD_MAX_MEMORY_SIZE = EVIDENCE_MAX_BYTES + (1024 * 1024)
FILE_UPLOAD_MAX_MEMORY_SIZE = 2 * 1024 * 1024
DATA_UPLOAD_MAX_NUMBER_FIELDS = 500
# Abort multipart uploads that exceed the evidence cap even when Content-Length
# is omitted or forged (see shifts.upload_handlers).
FILE_UPLOAD_HANDLERS = [
    "shifts.upload_handlers.SizeLimitedMemoryFileUploadHandler",
    "shifts.upload_handlers.SizeLimitedTemporaryFileUploadHandler",
]

# Trusted reverse-proxy hop count for client IP. 0 (default) ignores
# X-Forwarded-For entirely and uses REMOTE_ADDR — safe without a stripping proxy.
NUM_PROXIES = int(env("NUM_PROXIES", default=0))

# Fernet key for IntegrationConnection.encrypted_secrets. Generate with:
#   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
# Required in production; derived from SECRET_KEY only in development/tests.
FIELD_ENCRYPTION_KEY = env("FIELD_ENCRYPTION_KEY", default="")
if not IS_DEV and not RUNNING_TESTS and not FIELD_ENCRYPTION_KEY:
    raise ImproperlyConfigured(
        "FIELD_ENCRYPTION_KEY is required in production "
        "(Fernet key for integration secrets at rest)."
    )

REST_FRAMEWORK = {
    # ApiToken first: DRF takes WWW-Authenticate from the *first* authenticator,
    # and SessionAuthentication supplies none -- which silently downgrades every
    # 401 to a 403 and leaves Bearer clients with no way to detect a bad token.
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "shifts.authentication.ApiTokenAuthentication",
        "rest_framework.authentication.SessionAuthentication",
    ],
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"],
    "DEFAULT_PAGINATION_CLASS": "shifts.pagination.TimestampCursorPagination",
    "PAGE_SIZE": 50,
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    "EXCEPTION_HANDLER": "shifts.api.shift_os_exception_handler",
    "DEFAULT_THROTTLE_CLASSES": [
        "rest_framework.throttling.UserRateThrottle",
        "rest_framework.throttling.AnonRateThrottle",
    ],
    "DEFAULT_THROTTLE_RATES": {"user": "1000/hour", "anon": "20/hour"},
}

SPECTACULAR_SETTINGS = {
    "TITLE": "Shift OS API",
    "DESCRIPTION": "Operating-floor API for locations, dashboards, tasks, corrective actions, exports, and offline replay.",
    "VERSION": "1.0.0",
    "SERVE_INCLUDE_SCHEMA": False,
    "SECURITY": [{"bearerAuth": []}],
    "APPEND_COMPONENTS": {
        "securitySchemes": {
            "bearerAuth": {
                "type": "http",
                "scheme": "bearer",
                "bearerFormat": "prefix.secret",
            }
        }
    },
}

# drf-spectacular's schema-completeness hints (couldn't auto-infer a serializer
# for a plain APIView) are informational, not deployment issues -- keep them out
# of `check --deploy --fail-level WARNING`. The schema still generates and serves.
SILENCED_SYSTEM_CHECKS = ["drf_spectacular.W001", "drf_spectacular.W002"]

# --- Email -----------------------------------------------------------------
# The handoff dispatch pipeline sends mail. Without these it silently fell back
# to SMTP on localhost, so every dispatch burned its retries and landed FAILED.
if IS_DEV:
    EMAIL_BACKEND = env(
        "EMAIL_BACKEND", default="django.core.mail.backends.console.EmailBackend"
    )
else:
    EMAIL_BACKEND = env("EMAIL_BACKEND", default="django.core.mail.backends.smtp.EmailBackend")
EMAIL_HOST = env("EMAIL_HOST", default="")
EMAIL_PORT = env("EMAIL_PORT")
EMAIL_HOST_USER = env("EMAIL_HOST_USER", default="")
EMAIL_HOST_PASSWORD = env("EMAIL_HOST_PASSWORD", default="")
EMAIL_USE_TLS = env("EMAIL_USE_TLS")
DEFAULT_FROM_EMAIL = env("DEFAULT_FROM_EMAIL", default="shift-os@localhost")
EMAIL_TIMEOUT = 10

if not IS_DEV and EMAIL_BACKEND.endswith("smtp.EmailBackend") and not EMAIL_HOST:
    raise ImproperlyConfigured(
        "EMAIL_HOST is required in production: handoff dispatch sends mail. "
        "Set EMAIL_HOST, or set EMAIL_BACKEND explicitly to opt out."
    )

# Outbox webhook delivery. Short by design: drain_outbox runs every 30s and a
# slow subscriber must not hold the worker.
WEBHOOK_TIMEOUT_SECONDS = env("WEBHOOK_TIMEOUT_SECONDS", default=5.0)

# --- Billing ----------------------------------------------------------------
# "fake" runs the whole subscription flow locally (dev/tests); "stripe" calls
# the real API and requires the keys below. Production refuses FakeGateway
# unless BILLING_ALLOW_FAKE is explicitly set.
BILLING_GATEWAY = env("BILLING_GATEWAY", default="fake")
BILLING_ALLOW_FAKE = env.bool(
    "BILLING_ALLOW_FAKE", default=IS_DEV or RUNNING_TESTS
)
# Absolute base for links baked into outbound email (team invitations, etc.),
# where there is no request to derive the host from.
PUBLIC_BASE_URL = env("PUBLIC_BASE_URL", default="http://localhost:8000")
if not IS_DEV and not RUNNING_TESTS:
    _pub = (PUBLIC_BASE_URL or "").lower()
    if (
        not _pub
        or "localhost" in _pub
        or "127.0.0.1" in _pub
        or not _pub.startswith(("http://", "https://"))
    ):
        raise ImproperlyConfigured(
            "PUBLIC_BASE_URL must be an absolute non-localhost URL in production "
            "(used for invitation and operational email links)."
        )
# Ops inbox for GDPR erasure requests (falls back to DEFAULT_FROM_EMAIL).
OPS_ALERT_EMAIL = env("OPS_ALERT_EMAIL", default="")
INVITE_TTL_DAYS = int(env("INVITE_TTL_DAYS", default=14))

# AI shift summaries. "fake" is a deterministic, offline summariser (default);
# "anthropic" calls Claude and needs the key + the `anthropic` package
# (see requirements-ai.txt).
AI_PROVIDER = env("AI_PROVIDER", default="fake")
AI_MODEL = env("AI_MODEL", default="claude-sonnet-5")
ANTHROPIC_API_KEY = env("ANTHROPIC_API_KEY", default="")

# Labor / scheduling partners (7shifts, HotSchedules, Sling, When I Work).
# LABOR_USE_FAKE forces FakeLaborGateway for all providers (tests/dev demos).
LABOR_USE_FAKE = env.bool("LABOR_USE_FAKE", default=IS_DEV or RUNNING_TESTS)
LABOR_ALLOW_FAKE = env.bool("LABOR_ALLOW_FAKE", default=IS_DEV or RUNNING_TESTS)
HOTSCHEDULES_API_BASE = env(
    "HOTSCHEDULES_API_BASE", default="https://www.hotschedules.com/hs/api"
)

# Optional SMS / Web Push channels (log-only until credentials are set).
SMS_BACKEND = env("SMS_BACKEND", default="fake")
TWILIO_ACCOUNT_SID = env("TWILIO_ACCOUNT_SID", default="")
TWILIO_AUTH_TOKEN = env("TWILIO_AUTH_TOKEN", default="")
TWILIO_FROM_NUMBER = env("TWILIO_FROM_NUMBER", default="")
WEB_PUSH_VAPID_PRIVATE_KEY = env("WEB_PUSH_VAPID_PRIVATE_KEY", default="")
WEB_PUSH_VAPID_PUBLIC_KEY = env("WEB_PUSH_VAPID_PUBLIC_KEY", default="")
WEB_PUSH_VAPID_SUBJECT = env("WEB_PUSH_VAPID_SUBJECT", default="mailto:ops@shiftos.local")
# Host suffixes accepted for Web Push subscriptions (EMAIL2 SSRF allowlist).
_DEFAULT_PUSH_SUFFIXES = (
    "fcm.googleapis.com,android.googleapis.com,"
    "push.services.mozilla.com,push.cdn.mozilla.net,"
    "push.apple.com,notify.windows.com,wns.windows.com"
)
if IS_DEV or RUNNING_TESTS:
    _DEFAULT_PUSH_SUFFIXES += ",push.example"
WEB_PUSH_ALLOWED_HOST_SUFFIXES = tuple(
    s.strip()
    for s in env("WEB_PUSH_ALLOWED_HOST_SUFFIXES", default=_DEFAULT_PUSH_SUFFIXES).split(",")
    if s.strip()
)

BILLING_TRIAL_DAYS = int(env("BILLING_TRIAL_DAYS", default=14))
BILLING_PERIOD_DAYS = int(env("BILLING_PERIOD_DAYS", default=30))
# Failed collection attempts before a past-due subscription is canceled.
BILLING_DUNNING_MAX_ATTEMPTS = int(env("BILLING_DUNNING_MAX_ATTEMPTS", default=3))
_BILLING_WEBHOOK_SECRET_DEFAULT = "dev-billing-webhook-secret"
BILLING_WEBHOOK_SECRET = env("BILLING_WEBHOOK_SECRET", default=_BILLING_WEBHOOK_SECRET_DEFAULT)
# Fallback display only; billing view prefers Plan.base_price_display.
BILLING_PRICE_DISPLAY = "$49 / month"
STRIPE_SECRET_KEY = env("STRIPE_SECRET_KEY", default="")
STRIPE_WEBHOOK_SECRET = env("STRIPE_WEBHOOK_SECRET", default="")
STRIPE_PRICE_ID = env("STRIPE_PRICE_ID", default="")
STRIPE_PRICE_ID_STARTER = env("STRIPE_PRICE_ID_STARTER", default="")
STRIPE_PRICE_ID_PRO = env("STRIPE_PRICE_ID_PRO", default="")

if not IS_DEV and not RUNNING_TESTS and BILLING_GATEWAY == "fake" and not BILLING_ALLOW_FAKE:
    raise ImproperlyConfigured(
        "BILLING_GATEWAY=fake is not allowed in production. Set BILLING_GATEWAY=stripe "
        "or explicitly set BILLING_ALLOW_FAKE=1 if you intend a non-charging deploy."
    )

if not IS_DEV and not RUNNING_TESTS and LABOR_USE_FAKE and not LABOR_ALLOW_FAKE:
    raise ImproperlyConfigured(
        "LABOR_USE_FAKE=1 is not allowed in production. Unset LABOR_USE_FAKE "
        "or explicitly set LABOR_ALLOW_FAKE=1 for a demo-only deploy."
    )

# HotSchedules base must be https to a non-private host (settings-only; no tenant override).
if not IS_DEV and not RUNNING_TESTS:
    from urllib.parse import urlparse as _urlparse

    _hs = _urlparse(HOTSCHEDULES_API_BASE)
    if _hs.scheme != "https" or not _hs.hostname:
        raise ImproperlyConfigured(
            "HOTSCHEDULES_API_BASE must be an https URL with a host "
            "(tenant config.api_base is ignored)."
        )

if BILLING_GATEWAY == "stripe" and not RUNNING_TESTS:
    try:
        import stripe  # noqa: F401
    except ImportError as exc:
        raise ImproperlyConfigured(
            "BILLING_GATEWAY=stripe requires the 'stripe' package (see requirements.txt)."
        ) from exc
    if not STRIPE_SECRET_KEY:
        raise ImproperlyConfigured("BILLING_GATEWAY=stripe requires STRIPE_SECRET_KEY.")
    if not STRIPE_WEBHOOK_SECRET:
        raise ImproperlyConfigured(
            "BILLING_GATEWAY=stripe requires STRIPE_WEBHOOK_SECRET "
            "(paid checkouts unlock only via verified webhooks)."
        )
    if not (STRIPE_PRICE_ID or STRIPE_PRICE_ID_STARTER or STRIPE_PRICE_ID_PRO):
        raise ImproperlyConfigured(
            "BILLING_GATEWAY=stripe requires STRIPE_PRICE_ID "
            "(or STRIPE_PRICE_ID_STARTER / STRIPE_PRICE_ID_PRO)."
        )

if AI_PROVIDER == "anthropic":
    try:
        import anthropic  # noqa: F401
    except ImportError as exc:
        raise ImproperlyConfigured(
            "AI_PROVIDER=anthropic requires the 'anthropic' package "
            "(see requirements-ai.txt)."
        ) from exc
    if not RUNNING_TESTS and not ANTHROPIC_API_KEY:
        raise ImproperlyConfigured(
            "AI_PROVIDER=anthropic requires ANTHROPIC_API_KEY."
        )

BILLING_WEBHOOK_MAX_BYTES = int(env("BILLING_WEBHOOK_MAX_BYTES", default=262_144))

# The billing webhook (/billing/webhook/) is public and HMAC-verified against
# BILLING_WEBHOOK_SECRET. Booting production with the shipped dev default would
# make webhooks that mutate subscription status forgeable, so fail closed --
# exactly like SECRET_KEY.
if not IS_DEV and BILLING_WEBHOOK_SECRET in ("", _BILLING_WEBHOOK_SECRET_DEFAULT):
    raise ImproperlyConfigured(
        "BILLING_WEBHOOK_SECRET must be set to a non-default value in production."
    )

# Web-surface rate limiting (shifts.ratelimit). Off under the test runner so
# shared-cache counters don't bleed across the suite; on everywhere else.
RATELIMIT_ENABLE = env.bool("RATELIMIT_ENABLE", default=not RUNNING_TESTS)

# Run exactly ONE `celery beat` scheduler. Two schedulers would double-fire every
# periodic job (the schedule has no cross-instance lock); scale workers freely,
# but keep beat a singleton (see Procfile: one `beat` process).
CELERY_BROKER_URL = env("CELERY_BROKER_URL", default="redis://localhost:6379/0")
CELERY_RESULT_BACKEND = env("CELERY_RESULT_BACKEND", default=CELERY_BROKER_URL)
CELERY_TASK_ALWAYS_EAGER = env("CELERY_TASK_ALWAYS_EAGER")
CELERY_TASK_ACKS_LATE = True
CELERY_TASK_REJECT_ON_WORKER_LOST = True
# Soft limit lets long exports finish cleanup; hard limit kills wedged workers
# so a deploy drain cannot hang forever on one task.
CELERY_TASK_SOFT_TIME_LIMIT = int(env("CELERY_TASK_SOFT_TIME_LIMIT", default=300))
CELERY_TASK_TIME_LIMIT = int(env("CELERY_TASK_TIME_LIMIT", default=360))
# Bound a single connect attempt so a producer (enqueue_on_commit, retry=False)
# fails in seconds if the broker is down rather than hanging the web request
# through a 20-retry reconnect loop.
CELERY_BROKER_TRANSPORT_OPTIONS = {"socket_connect_timeout": 3, "socket_timeout": 3}
if not IS_DEV and not RUNNING_TESTS:
    _broker = (CELERY_BROKER_URL or "").lower()
    if not _broker or "localhost" in _broker or "127.0.0.1" in _broker:
        raise ImproperlyConfigured(
            "CELERY_BROKER_URL must be set to a non-localhost broker in production."
        )
# Hour (venue-local is approximated by the worker's TIME_ZONE) to send the daily
# operational digest. A morning send is the whole point -- a digest that lands at
# a random 24h offset from worker start is noise.
from celery.schedules import crontab  # noqa: E402

DIGEST_HOUR = int(env("DIGEST_HOUR", default=7))
CELERY_BEAT_SCHEDULE = {
    "sweep-overdue": {"task": "shifts.tasks.sweep_overdue", "schedule": 300.0},
    "materialize-upcoming": {"task": "shifts.tasks.materialize_upcoming", "schedule": 900.0},
    "expand-recurring-rules": {"task": "shifts.tasks.expand_recurring_rules", "schedule": 3600.0},
    "drain-outbox": {"task": "shifts.tasks.drain_outbox", "schedule": 30.0},
    "sweep-escalations": {"task": "shifts.tasks.sweep_escalations", "schedule": 120.0},
    "apply-retention": {"task": "shifts.tasks.apply_retention_policies", "schedule": 60 * 60 * 24.0},
    "cert-expiry": {"task": "shifts.tasks.sweep_certification_expiry", "schedule": 60 * 60 * 12.0},
    "daily-digests": {
        "task": "shifts.tasks.send_daily_digests",
        "schedule": crontab(hour=DIGEST_HOUR, minute=0),
    },
    "weekly-owner-emails": {
        "task": "shifts.tasks.send_weekly_owner_emails",
        "schedule": crontab(hour=DIGEST_HOUR, minute=15, day_of_week=1),
    },
    "close-billing-periods": {
        "task": "shifts.tasks.close_billing_periods",
        "schedule": crontab(hour=2, minute=0),
    },
    "run-dunning": {"task": "shifts.tasks.run_dunning", "schedule": crontab(hour=3, minute=0)},
    # Catches exports/rollouts/dispatches whose at-commit enqueue failed (broker
    # briefly down); they sit PENDING and this re-runs them inline.
    "reconcile-pending-jobs": {"task": "shifts.tasks.reconcile_pending_jobs", "schedule": 120.0},
}

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "filters": {
        "request_id": {"()": "shifts.middleware.RequestIDLogFilter"},
    },
    "formatters": {
        # request_id ties a log line to a single request (RequestIDMiddleware).
        "verbose": {"format": "{levelname} {asctime} {name} [req:{request_id}] {message}", "style": "{"},
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler", "formatter": "verbose", "filters": ["request_id"],
        },
    },
    "root": {"handlers": ["console"], "level": env("LOG_LEVEL", default="INFO")},
    "loggers": {
        "django.security": {"handlers": ["console"], "level": "WARNING", "propagate": False},
        "shifts": {"handlers": ["console"], "level": env("LOG_LEVEL", default="INFO"), "propagate": False},
    },
}

_REDIS_CACHE_URL = env("REDIS_CACHE_URL", default="")
if _REDIS_CACHE_URL:
    CACHES = {
        "default": {
            "BACKEND": "django_redis.cache.RedisCache",
            "LOCATION": _REDIS_CACHE_URL,
            "OPTIONS": {"CLIENT_CLASS": "django_redis.client.DefaultClient"},
        }
    }
elif not IS_DEV and not RUNNING_TESTS:
    raise ImproperlyConfigured(
        "REDIS_CACHE_URL is required in production so rate limits and caches "
        "are shared across gunicorn workers (LocMem is per-process)."
    )

if RUNNING_TESTS:
    # Transport-level redirects would 301 every test-client request; the rest of
    # the security posture stays live so tests exercise what production runs.
    SECURE_SSL_REDIRECT = False
    STORAGES["staticfiles"] = {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"}
    CELERY_TASK_ALWAYS_EAGER = True
    # A developer .env with REDIS_CACHE_URL must not force pytest onto a live
    # Redis (CI stays green without it; local would flake). LocMem is enough
    # for rate-limit and throttle tests.
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "shiftos-tests",
        }
    }

# Error tracking. Opt-in and fully optional: without a DSN (or without the
# sentry-sdk package installed) this is a no-op, so the app runs identically with
# or without it. PII capture is off by default -- this app handles staff data.
SENTRY_DSN = env("SENTRY_DSN", default="")
if SENTRY_DSN:
    try:
        import sentry_sdk
        from sentry_sdk.integrations.django import DjangoIntegration

        sentry_sdk.init(
            dsn=SENTRY_DSN,
            integrations=[DjangoIntegration()],
            environment=DJANGO_ENV,
            traces_sample_rate=float(env("SENTRY_TRACES_SAMPLE_RATE", default=0.0)),
            send_default_pii=False,
        )
    except ImportError as exc:
        if not IS_DEV and not RUNNING_TESTS:
            raise ImproperlyConfigured(
                "SENTRY_DSN is set but sentry-sdk is not installed. "
                "Install requirements-observability.txt or unset SENTRY_DSN."
            ) from exc
        import warnings

        warnings.warn("SENTRY_DSN is set but sentry-sdk is not installed.", stacklevel=2)
