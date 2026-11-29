"""Subscription entitlement checks shared by web, API, and policies."""
from __future__ import annotations

from django.core.exceptions import PermissionDenied


class SubscriptionBlocked(PermissionDenied):
    """Org has a subscription that is currently blocking access.

    Mapped to HTTP 402 in the API and to the billing/paywall UI on the web.
    """

    def __init__(self, message, *, organization=None):
        super().__init__(message)
        self.organization = organization


def subscription_for(organization):
    from .models import Subscription

    if organization is None:
        return None
    return Subscription.objects.filter(organization=organization).first()


def require_entitlement(organization) -> None:
    """Raise SubscriptionBlocked when the org's subscription gates access.

    Orgs with no Subscription row are never gated (internal/demo tenants).
    """
    sub = subscription_for(organization)
    if sub is not None and sub.is_blocking():
        raise SubscriptionBlocked(
            "This restaurant's subscription is inactive. Update billing to continue.",
            organization=organization,
        )


def organization_is_blocking(organization) -> bool:
    sub = subscription_for(organization)
    return sub is not None and sub.is_blocking()


def entitled_locations(user):
    """Locations the user can reach whose organizations are not paywalled."""
    from .policies import accessible_locations

    qs = accessible_locations(user).select_related("organization")
    # is_blocking() is Python-side (grace windows); filter in memory for correctness.
    allowed_ids = [loc.pk for loc in qs if not organization_is_blocking(loc.organization)]
    return qs.model.objects.filter(pk__in=allowed_ids).select_related("organization")
