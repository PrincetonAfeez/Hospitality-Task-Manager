"""URL routes for Shift OS."""
from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.contrib.auth import views as auth_views
from django.urls import include, path

from shifts.ratelimit import rate_limit
from shifts.views import (
    RateLimitedLoginView,
    RateLimitedPasswordResetConfirmView,
    RateLimitedPasswordResetView,
    healthz,
    readyz,
    service_worker,
)

# Brute-force protection on the Django admin login (same budget as /accounts/login/).
_admin_login = admin.site.login


@rate_limit("admin_login", limit=10, window=300)
def _rate_limited_admin_login(request, extra_context=None):
    return _admin_login(request, extra_context=extra_context)


admin.site.login = _rate_limited_admin_login

urlpatterns = [
    # Must be at the origin root: a worker cannot claim a scope above its own path.
    path("sw.js", service_worker, name="service_worker"),
    # Operational probes: unauthenticated, dependency-free liveness + readiness.
    path("healthz", healthz, name="healthz"),
    path("readyz", readyz, name="readyz"),
    path("admin/", admin.site.urls),
    path("accounts/login/", RateLimitedLoginView.as_view(), name="login"),
    path("accounts/logout/", auth_views.LogoutView.as_view(), name="logout"),
    # Self-serve password recovery (Django built-in flow).
    path(
        "accounts/password_reset/",
        RateLimitedPasswordResetView.as_view(),
        name="password_reset",
    ),
    path(
        "accounts/password_reset/done/",
        auth_views.PasswordResetDoneView.as_view(),
        name="password_reset_done",
    ),
    path(
        "accounts/reset/<uidb64>/<token>/",
        RateLimitedPasswordResetConfirmView.as_view(),
        name="password_reset_confirm",
    ),
    path(
        "accounts/reset/done/",
        auth_views.PasswordResetCompleteView.as_view(),
        name="password_reset_complete",
    ),
    path("api/v1/", include("shifts.api_urls")),
    path("", include("shifts.urls")),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
