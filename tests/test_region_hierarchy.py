"""Region/District hierarchy — module 3.

The risk in this module is the policy layer: region and org grants must *add*
access without weakening tenant isolation. These tests pin both halves.
"""
from __future__ import annotations

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase

from shifts.enums import CapabilityTier
from shifts.models import (
    Location,
    Membership,
    Organization,
    OrganizationMembership,
    Region,
    RegionMembership,
)
from shifts.policies import (
    NotAMember,
    accessible_locations,
    can_manage,
    effective_tier,
    require_tier,
)
from tests.factories import Tenant


def make_user(username):
    return get_user_model().objects.create_user(username, password="floor-pass-9871")


class RegionScaffold:
    """An org with a region containing two locations, plus a loose location."""

    def __init__(self, name="Org"):
        self.org = Organization.objects.create(name=name)
        self.region = Region.objects.create(organization=self.org, name=f"{name} West")
        self.loc_a = Location.objects.create(
            organization=self.org, name=f"{name} A", region=self.region,
            timezone="America/Los_Angeles",
        )
        self.loc_b = Location.objects.create(
            organization=self.org, name=f"{name} B", region=self.region,
            timezone="America/Los_Angeles",
        )
        # Same org, not in the region.
        self.loc_loose = Location.objects.create(
            organization=self.org, name=f"{name} Loose", timezone="America/Los_Angeles",
        )


class RegionGrantTests(TestCase):
    def setUp(self):
        self.s = RegionScaffold("Reg")
        self.area = make_user("area@x.com")
        RegionMembership.objects.create(
            user=self.area, region=self.s.region, capability_tier=CapabilityTier.MANAGER
        )

    def test_region_grant_reaches_every_location_in_the_region(self):
        locs = set(accessible_locations(self.area).values_list("id", flat=True))
        self.assertIn(self.s.loc_a.id, locs)
        self.assertIn(self.s.loc_b.id, locs)

    def test_region_grant_does_not_reach_a_loose_location(self):
        self.assertNotIn(
            self.s.loc_loose.id, set(accessible_locations(self.area).values_list("id", flat=True))
        )

    def test_effective_tier_from_region(self):
        self.assertEqual(effective_tier(self.area, self.s.loc_a), CapabilityTier.MANAGER)
        self.assertTrue(can_manage(self.area, self.s.loc_a))
        require_tier(self.area, self.s.loc_a, CapabilityTier.MANAGER)  # no raise

    def test_region_grant_does_not_confer_owner(self):
        from shifts.policies import InsufficientTier

        with self.assertRaises(InsufficientTier):
            require_tier(self.area, self.s.loc_a, CapabilityTier.OWNER)

    def test_deactivating_the_grant_revokes_access(self):
        RegionMembership.objects.filter(user=self.area).update(is_active=False)
        self.assertIsNone(effective_tier(self.area, self.s.loc_a))
        with self.assertRaises(NotAMember):
            require_tier(self.area, self.s.loc_a, CapabilityTier.STAFF)

    def test_deactivating_the_region_revokes_access(self):
        Region.objects.filter(pk=self.s.region.pk).update(is_active=False)
        self.assertIsNone(effective_tier(self.area, self.s.loc_a))

    def test_deactivating_a_location_revokes_access(self):
        Location.objects.filter(pk=self.s.loc_a.pk).update(is_active=False)
        # Request handlers fetch the location fresh through accessible_locations,
        # which filters is_active at the DB; effective_tier then sees is_active
        # False. (Refresh here to mirror that, rather than read a stale object.)
        self.s.loc_a.refresh_from_db()
        self.assertIsNone(effective_tier(self.area, self.s.loc_a))
        self.assertNotIn(
            self.s.loc_a.id, set(accessible_locations(self.area).values_list("id", flat=True))
        )


class OrgGrantTests(TestCase):
    def setUp(self):
        self.s = RegionScaffold("OrgG")
        self.owner = make_user("owner@x.com")
        OrganizationMembership.objects.create(
            user=self.owner, organization=self.s.org, capability_tier=CapabilityTier.OWNER
        )

    def test_org_grant_reaches_every_location_including_loose_ones(self):
        locs = set(accessible_locations(self.owner).values_list("id", flat=True))
        self.assertEqual(locs, {self.s.loc_a.id, self.s.loc_b.id, self.s.loc_loose.id})

    def test_org_grant_confers_owner_everywhere(self):
        for loc in (self.s.loc_a, self.s.loc_b, self.s.loc_loose):
            self.assertEqual(effective_tier(self.owner, loc), CapabilityTier.OWNER)


class EffectiveTierIsTheMaxTests(TestCase):
    def setUp(self):
        self.s = RegionScaffold("Max")
        self.user = make_user("dual@x.com")

    def test_higher_of_direct_and_region(self):
        # Direct STAFF at loc_a, but MANAGER across the region.
        Membership.objects.create(
            organization=self.s.org, user=self.user, location=self.s.loc_a,
            capability_tier=CapabilityTier.STAFF,
        )
        RegionMembership.objects.create(
            user=self.user, region=self.s.region, capability_tier=CapabilityTier.MANAGER
        )
        self.assertEqual(effective_tier(self.user, self.s.loc_a), CapabilityTier.MANAGER)

    def test_direct_higher_than_region(self):
        Membership.objects.create(
            organization=self.s.org, user=self.user, location=self.s.loc_a,
            capability_tier=CapabilityTier.OWNER,
        )
        RegionMembership.objects.create(
            user=self.user, region=self.s.region, capability_tier=CapabilityTier.MANAGER
        )
        self.assertEqual(effective_tier(self.user, self.s.loc_a), CapabilityTier.OWNER)


class IsolationTests(TestCase):
    """The additive grants must not create a cross-tenant path."""

    def test_region_grant_does_not_reach_another_org(self):
        a = RegionScaffold("IsoA")
        b = RegionScaffold("IsoB")
        area = make_user("area@x.com")
        RegionMembership.objects.create(
            user=area, region=a.region, capability_tier=CapabilityTier.MANAGER
        )
        self.assertIsNone(effective_tier(area, b.loc_a))
        self.assertNotIn(
            b.loc_a.id, set(accessible_locations(area).values_list("id", flat=True))
        )

    def test_org_grant_does_not_reach_another_org(self):
        a = RegionScaffold("IsoOrgA")
        b = RegionScaffold("IsoOrgB")
        owner = make_user("o@x.com")
        OrganizationMembership.objects.create(
            user=owner, organization=a.org, capability_tier=CapabilityTier.OWNER
        )
        self.assertIsNone(effective_tier(owner, b.loc_a))

    def test_a_region_cannot_group_a_location_from_another_org(self):
        a = RegionScaffold("CrossA")
        b = RegionScaffold("CrossB")
        b.loc_a.region = a.region  # a's region, b's location
        with self.assertRaises(ValidationError):
            b.loc_a.full_clean()


class ExistingBehaviorUnchangedTests(TestCase):
    """The direct-membership path -- the whole hardened core -- must be intact."""

    def test_direct_staff_is_still_only_staff(self):
        t = Tenant("Direct")
        staff = t.member("s@x.com", CapabilityTier.STAFF)
        self.assertEqual(effective_tier(staff, t.location), CapabilityTier.STAFF)
        self.assertFalse(can_manage(staff, t.location))

    def test_a_non_member_still_has_no_access(self):
        t = Tenant("Direct2")
        outsider = make_user("out@x.com")
        self.assertIsNone(effective_tier(outsider, t.location))
        with self.assertRaises(NotAMember):
            require_tier(outsider, t.location, CapabilityTier.STAFF)


class IntegrationTests(TestCase):
    """A regional manager acts at a location with no direct membership there."""

    def setUp(self):
        self.s = RegionScaffold("Int")
        self.area = make_user("area@x.com")
        RegionMembership.objects.create(
            user=self.area, region=self.s.region, capability_tier=CapabilityTier.MANAGER
        )

    def test_regional_manager_sees_the_manager_scorecard(self):
        self.assertTrue(self.client.login(username="area@x.com", password="floor-pass-9871"))
        # A location they only reach through the region.
        response = self.client.get(f"/locations/{self.s.loc_a.id}/scorecard/")
        self.assertEqual(response.status_code, 200)

    def test_regional_manager_cannot_see_a_loose_location(self):
        self.assertTrue(self.client.login(username="area@x.com", password="floor-pass-9871"))
        response = self.client.get(f"/locations/{self.s.loc_loose.id}/scorecard/")
        self.assertEqual(response.status_code, 404)

    def test_the_scorecard_rollup_spans_the_region(self):
        from shifts.analytics import rollup

        cards = rollup(accessible_locations(self.area))
        names = {c["location_name"] for c in cards}
        self.assertEqual(names, {self.s.loc_a.name, self.s.loc_b.name})
