"""Side effects for membership changes (seat metering)."""
from __future__ import annotations

from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver


def _sync_organization_seats(organization_id) -> None:
    if not organization_id:
        return
    from .models import Subscription
    from .services import sync_subscription_seats

    sub = Subscription.objects.filter(organization_id=organization_id).first()
    if sub is not None:
        sync_subscription_seats(sub)


@receiver(post_save, sender="shifts.Membership")
@receiver(post_delete, sender="shifts.Membership")
def membership_seat_sync(sender, instance, **kwargs):
    _sync_organization_seats(getattr(instance, "organization_id", None))


@receiver(post_save, sender="shifts.OrganizationMembership")
@receiver(post_delete, sender="shifts.OrganizationMembership")
def org_membership_seat_sync(sender, instance, **kwargs):
    _sync_organization_seats(getattr(instance, "organization_id", None))


@receiver(post_save, sender="shifts.RegionMembership")
@receiver(post_delete, sender="shifts.RegionMembership")
def region_membership_seat_sync(sender, instance, **kwargs):
    region = getattr(instance, "region", None)
    org_id = getattr(region, "organization_id", None) if region is not None else None
    if org_id is None and getattr(instance, "region_id", None):
        from .models import Region

        org_id = (
            Region.objects.filter(pk=instance.region_id)
            .values_list("organization_id", flat=True)
            .first()
        )
    _sync_organization_seats(org_id)
