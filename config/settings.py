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
    "django_htmx",
    "shifts",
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
    "django_htmx.middleware.HtmxMiddleware",
]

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
    "EXCEPTION_HANDLER": "shifts.api.shift_os_exception_handler",
    "DEFAULT_THROTTLE_CLASSES": [
        "rest_framework.throttling.UserRateThrottle",
        "rest_framework.throttling.AnonRateThrottle",
    ],
    "DEFAULT_THROTTLE_RATES": {"user": "1000/hour", "anon": "20/hour"},
}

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

CELERY_BROKER_URL = env("CELERY_BROKER_URL", default="redis://localhost:6379/0")
CELERY_RESULT_BACKEND = env("CELERY_RESULT_BACKEND", default=CELERY_BROKER_URL)
CELERY_TASK_ALWAYS_EAGER = env("CELERY_TASK_ALWAYS_EAGER")
CELERY_TASK_ACKS_LATE = True
CELERY_TASK_REJECT_ON_WORKER_LOST = True
# Bound a single connect attempt so a producer (enqueue_on_commit, retry=False)
# fails in seconds if the broker is down rather than hanging the web request
# through a 20-retry reconnect loop.
CELERY_BROKER_TRANSPORT_OPTIONS = {"socket_connect_timeout": 3, "socket_timeout": 3}
CELERY_BEAT_SCHEDULE = {
    "sweep-overdue": {"task": "shifts.tasks.sweep_overdue", "schedule": 300.0},
    "materialize-upcoming": {"task": "shifts.tasks.materialize_upcoming", "schedule": 900.0},
    "expand-recurring-rules": {"task": "shifts.tasks.expand_recurring_rules", "schedule": 3600.0},
    "drain-outbox": {"task": "shifts.tasks.drain_outbox", "schedule": 30.0},
    "sweep-escalations": {"task": "shifts.tasks.sweep_escalations", "schedule": 120.0},
    "apply-retention": {"task": "shifts.tasks.apply_retention_policies", "schedule": 60 * 60 * 24.0},
    # Catches exports/rollouts/dispatches whose at-commit enqueue failed (broker
    # briefly down); they sit PENDING and this re-runs them inline.
    "reconcile-pending-jobs": {"task": "shifts.tasks.reconcile_pending_jobs", "schedule": 120.0},
}

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "verbose": {"format": "{levelname} {asctime} {name} {message}", "style": "{"},
    },
    "handlers": {
        "console": {"class": "logging.StreamHandler", "formatter": "verbose"},
    },
    "root": {"handlers": ["console"], "level": env("LOG_LEVEL", default="INFO")},
    "loggers": {
        "django.security": {"handlers": ["console"], "level": "WARNING", "propagate": False},
        "shifts": {"handlers": ["console"], "level": env("LOG_LEVEL", default="INFO"), "propagate": False},
    },
}

if env("REDIS_CACHE_URL", default=""):
    CACHES = {
        "default": {
            "BACKEND": "django_redis.cache.RedisCache",
            "LOCATION": env("REDIS_CACHE_URL"),
            "OPTIONS": {"CLIENT_CLASS": "django_redis.client.DefaultClient"},
        }
    }

if RUNNING_TESTS:
    # Transport-level redirects would 301 every test-client request; the rest of
    # the security posture stays live so tests exercise what production runs.
    SECURE_SSL_REDIRECT = False
    STORAGES["staticfiles"] = {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"}
    CELERY_TASK_ALWAYS_EAGER = True
