"""Contextual authorization for web, API, and background-assisted workflows.

Access to a location comes from three sources, and a user's *effective* tier
there is the highest any of them grants:

* a direct ``Membership`` at the location (also the only source of station
  scoping);
* a ``RegionMembership`` at the location's region (an area manager);
* an ``OrganizationMembership`` at the location's organization (a multi-region
  owner).

The region and org grants are additive -- the per-location Membership model and
its station scoping are untouched -- so an area manager holds their tier at
every location in the region without a row per site.
"""
from __future__ import annotations

from dataclasses import dataclass

from django.core.exceptions import PermissionDenied
from django.db.models import Max

from .enums import CapabilityTier
from .models import (
    Location,
    Membership,
    OrganizationMembership,
    RegionMembership,
    Station,
)


class NotAMember(Exception):
    """Map to 404 in request handlers to avoid tenant existence leakage."""


class InsufficientTier(PermissionDenied):
    """Map to 403 when membership exists but the action is too privileged.

    Subclasses PermissionDenied so an unhandled escape still yields 403 rather
    than a 500 from any layer that forgets to translate it.
    """


@dataclass(frozen=True)
class AccessGrant:
    """A resolved right to act at a location, from whatever source(s) granted it.

    Stands in for a Membership where callers only need the effective tier (they
    read ``.capability_tier``). Station scoping still comes from the direct
    Membership, via station_ids_for.
    """

    capability_tier: int
    source: str  # "location" | "region" | "organization"


def membership_for(user, location: Location) -> Membership | None:
    """The user's direct location membership, or None. Deliberately uncached.

    This is the sole source of station scoping, so it stays direct-only: region
    and org grants confer a tier but no station assignment.
    """
    if not getattr(user, "is_authenticated", False):
        return None
    return (
        Membership.objects.filter(
            user=user,
            location=location,
            is_active=True,
            # An offboarded tenant must lose access; is_active existed on both
            # Location and Organization but was never consulted.
            location__is_active=True,
            location__organization__is_active=True,
        )
        .select_related("location", "organization")
        .prefetch_related("stations")
        .first()
    )


def _region_tier(user, location: Location) -> int | None:
    if not location.region_id:
        return None
    return (
        RegionMembership.objects.filter(
            user=user,
            region_id=location.region_id,
            is_active=True,
            region__is_active=True,
        ).aggregate(t=Max("capability_tier"))["t"]
    )


def _org_tier(user, location: Location) -> int | None:
    return (
        OrganizationMembership.objects.filter(
            user=user,
            organization_id=location.organization_id,
            is_active=True,
        ).aggregate(t=Max("capability_tier"))["t"]
    )


def effective_tier(user, location: Location) -> int | None:
    """The highest capability tier the user holds at a location, or None.

    None means no access at all -- the caller should treat the location as if it
    does not exist (404), not merely as forbidden (403).
    """
    if not getattr(user, "is_authenticated", False):
        return None
    # A deactivated tenant or location grants nothing, whatever the memberships.
    if not location.is_active or not location.organization.is_active:
        return None

    tiers = []
    direct = Membership.objects.filter(
        user=user, location=location, is_active=True
    ).aggregate(t=Max("capability_tier"))["t"]
    if direct is not None:
        tiers.append(direct)
    region = _region_tier(user, location)
    if region is not None:
        tiers.append(region)
    org = _org_tier(user, location)
    if org is not None:
        tiers.append(org)
    return max(tiers) if tiers else None


def accessible_locations(user):
    """Every location the user can reach, from any grant source."""
    if not getattr(user, "is_authenticated", False):
        return Location.objects.none()
    active = {"is_active": True, "organization__is_active": True}
    direct = Location.objects.filter(
        memberships__user=user, memberships__is_active=True, **active
    )
    via_region = Location.objects.filter(
        region__is_active=True,
        region__region_memberships__user=user,
        region__region_memberships__is_active=True,
        **active,
    )
    via_org = Location.objects.filter(
        organization__organization_memberships__user=user,
        organization__organization_memberships__is_active=True,
        **active,
    )
    return (direct | via_region | via_org).distinct()


def require_member(user, location: Location, *, check_entitlement: bool = True) -> AccessGrant:
    """Raise NotAMember unless the user has some access to the location."""
    membership = membership_for(user, location)
    if membership is not None:
        # Still resolve the effective tier: a store manager who is also an area
        # manager acts at the higher of the two.
        tier = effective_tier(user, location) or membership.capability_tier
        grant = AccessGrant(capability_tier=tier, source="location")
    else:
        tier = effective_tier(user, location)
        if tier is None:
            raise NotAMember()
        grant = AccessGrant(capability_tier=tier, source="region_or_org")
    if check_entitlement:
        from .entitlement import require_entitlement

        require_entitlement(location.organization)
    return grant


def require_tier(user, location: Location, minimum: int, *, check_entitlement: bool = True) -> AccessGrant:
    grant = require_member(user, location, check_entitlement=check_entitlement)
    if grant.capability_tier < minimum:
        raise InsufficientTier(
            f"This action requires {CapabilityTier(minimum).label} or above."
        )
    return grant


def effective_org_tier(user, organization) -> int | None:
    """The highest tier a user holds anywhere in an organization.

    For org-level actions (managing certifications, training resources) that are
    not tied to one location. Considers org, region and any-location grants.
    """
    if not getattr(user, "is_authenticated", False) or not organization.is_active:
        return None
    tiers = []
    org = OrganizationMembership.objects.filter(
        user=user, organization=organization, is_active=True
    ).aggregate(t=Max("capability_tier"))["t"]
    if org is not None:
        tiers.append(org)
    region = RegionMembership.objects.filter(
        user=user, region__organization=organization, is_active=True, region__is_active=True
    ).aggregate(t=Max("capability_tier"))["t"]
    if region is not None:
        tiers.append(region)
    direct = Membership.objects.filter(
        user=user, location__organization=organization, is_active=True, location__is_active=True
    ).aggregate(t=Max("capability_tier"))["t"]
    if direct is not None:
        tiers.append(direct)
    return max(tiers) if tiers else None


def require_org_tier(user, organization, minimum: int, *, check_entitlement: bool = True):
    tier = effective_org_tier(user, organization)
    if tier is None:
        raise NotAMember()
    if tier < minimum:
        raise InsufficientTier(
            f"This action requires {CapabilityTier(minimum).label} or above in the organization."
        )
    if check_entitlement:
        from .entitlement import require_entitlement

        require_entitlement(organization)
    return tier


def can_manage(user, location: Location) -> bool:
    tier = effective_tier(user, location)
    return tier is not None and tier >= CapabilityTier.MANAGER


def can_own(user, location: Location) -> bool:
    tier = effective_tier(user, location)
    return tier is not None and tier >= CapabilityTier.OWNER


def station_ids_for(user, location: Location) -> set[int]:
    membership = membership_for(user, location)
    if membership is None:
        return set()
    return {station.id for station in membership.stations.all()}


def can_see_task(user, task) -> bool:
    grant = require_member(user, task.location)
    if grant.capability_tier >= CapabilityTier.MANAGER:
        return True
    task_station_ids = {station.id for station in task.stations.all()}
    return not task_station_ids or bool(task_station_ids & station_ids_for(user, task.location))


def can_act_on_station(user, location: Location, station: Station | None) -> bool:
    grant = require_member(user, location)
    if grant.capability_tier >= CapabilityTier.MANAGER:
        return True
    if station is None:
        return True
    return station.id in station_ids_for(user, location)
