"""Contextual authorization for web, API, and background-assisted workflows."""
from __future__ import annotations

from .enums import CapabilityTier
from .models import Location, Membership, Station


class NotAMember(Exception):
    """Map to 404 in request handlers to avoid tenant existence leakage."""


class InsufficientTier(Exception):
    """Map to 403 when membership exists but the action is too privileged."""


def membership_for(user, location: Location) -> Membership | None:
    if not getattr(user, "is_authenticated", False):
        return None
    return (
        Membership.objects.filter(user=user, location=location, is_active=True)
        .select_related("location", "organization")
        .prefetch_related("stations")
        .first()
    )


def accessible_locations(user):
    return Location.objects.filter(memberships__user=user, memberships__is_active=True).distinct()


def require_member(user, location: Location) -> Membership:
    membership = membership_for(user, location)
    if membership is None:
        raise NotAMember()
    return membership


def require_tier(user, location: Location, minimum: int) -> Membership:
    membership = require_member(user, location)
    if membership.capability_tier < minimum:
        raise InsufficientTier()
    return membership


def can_manage(user, location: Location) -> bool:
    membership = membership_for(user, location)
    return bool(membership and membership.capability_tier >= CapabilityTier.MANAGER)


def can_own(user, location: Location) -> bool:
    membership = membership_for(user, location)
    return bool(membership and membership.capability_tier >= CapabilityTier.OWNER)


def station_ids_for(user, location: Location) -> set[int]:
    membership = membership_for(user, location)
    if membership is None:
        return set()
    return set(membership.stations.values_list("id", flat=True))


def can_see_task(user, task) -> bool:
    membership = require_member(user, task.location)
    if membership.capability_tier >= CapabilityTier.MANAGER:
        return True
    task_station_ids = set(task.stations.values_list("id", flat=True))
    return not task_station_ids or bool(task_station_ids & station_ids_for(user, task.location))


def can_act_on_station(user, location: Location, station: Station | None) -> bool:
    membership = require_member(user, location)
    if membership.capability_tier >= CapabilityTier.MANAGER:
        return True
    if station is None:
        return True
    return station.id in station_ids_for(user, location)
