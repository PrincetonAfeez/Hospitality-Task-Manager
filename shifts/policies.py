"""Contextual authorization for web, API, and background-assisted workflows."""
from __future__ import annotations

from django.core.exceptions import PermissionDenied

from .enums import CapabilityTier
from .models import Location, Membership, Station


class NotAMember(Exception):
    """Map to 404 in request handlers to avoid tenant existence leakage."""


class InsufficientTier(PermissionDenied):
    """Map to 403 when membership exists but the action is too privileged.

    Subclasses PermissionDenied so an unhandled escape still yields 403 rather
    than a 500 from any layer that forgets to translate it.
    """


def membership_for(user, location: Location) -> Membership | None:
    """Resolve a live membership. Deliberately uncached.

    An earlier version memoised this on the user object. That is correct for the
    span of one request but wrong for anything long-lived -- a Celery task or a
    replay loop holding one user instance would keep authorising against a
    membership that had since been revoked. Authorisation reads the database.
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


def accessible_locations(user):
    if not getattr(user, "is_authenticated", False):
        return Location.objects.none()
    return Location.objects.filter(
        memberships__user=user,
        memberships__is_active=True,
        is_active=True,
        organization__is_active=True,
    ).distinct()


def require_member(user, location: Location) -> Membership:
    membership = membership_for(user, location)
    if membership is None:
        raise NotAMember()
    return membership


def require_tier(user, location: Location, minimum: int) -> Membership:
    membership = require_member(user, location)
    if membership.capability_tier < minimum:
        raise InsufficientTier(
            f"This action requires {CapabilityTier(minimum).label} or above."
        )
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
    return {station.id for station in membership.stations.all()}


def can_see_task(user, task) -> bool:
    membership = require_member(user, task.location)
    if membership.capability_tier >= CapabilityTier.MANAGER:
        return True
    task_station_ids = {station.id for station in task.stations.all()}
    return not task_station_ids or bool(task_station_ids & station_ids_for(user, task.location))


def can_act_on_station(user, location: Location, station: Station | None) -> bool:
    membership = require_member(user, location)
    if membership.capability_tier >= CapabilityTier.MANAGER:
        return True
    if station is None:
        return True
    return station.id in station_ids_for(user, location)
