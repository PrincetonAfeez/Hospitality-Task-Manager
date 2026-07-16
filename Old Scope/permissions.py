"""Contextual authorization for Shift OS.

Adopted verbatim from Project 76's per-context model, with the scope unit
swapped from "project" to "location" — and split onto the two axes the
hospitality domain actually has.

The authorization question is ALWAYS `(user, location) -> roles + tier`, never
a global lookup. There is exactly one place that answers it; both the web views
and the DRF API call these functions, so the API can never be a privilege
bypass. A non-member raises NotAMember, which the caller maps to 404 — no
membership means the location does not exist as far as that user is concerned
(no leakage of its existence).
"""
from __future__ import annotations

from .enums import CapabilityTier
from .models import Membership


class NotAMember(Exception):
    """Raised when a user has no membership in a location. Map to HTTP 404."""


class InsufficientTier(Exception):
    """Raised when a user is a member but lacks the required tier. Map to 403."""


def effective_tier(user, location) -> int | None:
    """Highest capability tier the user holds at this location, or None if they
    are not a member at all. A user may have several membership rows (multiple
    operational roles); the effective tier is the max."""
    tiers = Membership.objects.filter(user=user, location=location).values_list(
        "capability_tier", flat=True
    )
    tiers = list(tiers)
    return max(tiers) if tiers else None


def operational_roles(user, location) -> set[str]:
    """Operational roles the user holds at this location — drives which checklist
    tasks they see."""
    return set(
        Membership.objects.filter(user=user, location=location).values_list(
            "operational_role", flat=True
        )
    )


def require_member(user, location) -> int:
    """Gate every location-scoped action. Returns the effective tier; raises
    NotAMember (-> 404) if the user has no business here."""
    tier = effective_tier(user, location)
    if tier is None:
        raise NotAMember()
    return tier


def require_tier(user, location, minimum: int) -> int:
    """Gate an action that needs at least `minimum` capability tier."""
    tier = require_member(user, location)  # 404 first if not a member
    if tier < minimum:
        raise InsufficientTier()
    return tier


# Convenience predicates for templates / quick checks (non-raising).
def can_manage(user, location) -> bool:
    return (effective_tier(user, location) or 0) >= CapabilityTier.MANAGER


def can_own(user, location) -> bool:
    return (effective_tier(user, location) or 0) >= CapabilityTier.OWNER
