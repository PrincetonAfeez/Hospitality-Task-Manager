"""Template rollout governance — module 4."""
from __future__ import annotations

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase

from shifts.enums import (
    ApiScope,
    CapabilityTier,
    RolloutScope,
    RolloutState,
    RolloutTargetState,
)
from shifts.models import (
    ChecklistLibrary,
    ChecklistTemplate,
    LibraryTemplateVersion,
    Location,
    Membership,
    Organization,
    OrganizationMembership,
    Region,
    RegionMembership,
    TemplateItem,
    TemplateRollout,
)
from shifts.policies import InsufficientTier, NotAMember
from shifts.services import (
    execute_rollout,
    issue_api_token,
    request_template_rollout,
)


def make_user(username):
    return get_user_model().objects.create_user(username, password="floor-pass-9871")


PAYLOAD_V1 = {
    "checklists": [
        {"name": "Opening", "phase": "opening", "version": 1,
         "items": [{"key": "ice", "title": "Ice wells filled"},
                   {"key": "temp", "title": "Line temp log"}]}
    ]
}


class Chain:
    """An org with a region (two locations) and a loose location, plus a library."""

    def __init__(self, name="Chain"):
        self.org = Organization.objects.create(name=name)
        self.region = Region.objects.create(organization=self.org, name=f"{name} West")
        self.loc_a = Location.objects.create(
            organization=self.org, name=f"{name} A", region=self.region, timezone="America/Los_Angeles"
        )
        self.loc_b = Location.objects.create(
            organization=self.org, name=f"{name} B", region=self.region, timezone="America/Los_Angeles"
        )
        self.loc_loose = Location.objects.create(
            organization=self.org, name=f"{name} Loose", timezone="America/Los_Angeles"
        )
        self.library = ChecklistLibrary.objects.create(organization=self.org, name="Corp SOP")
        self.v1 = LibraryTemplateVersion.objects.create(
            organization=self.org, library=self.library, version=1, payload=PAYLOAD_V1
        )

    def owner(self, username="owner@x.com"):
        u = make_user(username)
        OrganizationMembership.objects.create(
            user=u, organization=self.org, capability_tier=CapabilityTier.OWNER
        )
        return u

    def area_manager(self, username="area@x.com"):
        u = make_user(username)
        RegionMembership.objects.create(
            user=u, region=self.region, capability_tier=CapabilityTier.MANAGER
        )
        return u


class OrgRolloutTests(TestCase):
    def setUp(self):
        self.c = Chain("Org")
        self.owner = self.c.owner()

    def test_org_rollout_targets_every_active_location(self):
        rollout = request_template_rollout(
            actor=self.owner, source_version=self.c.v1, scope=RolloutScope.ORGANIZATION
        )
        self.assertEqual(rollout.total, 3)
        self.assertEqual(rollout.state, RolloutState.PENDING)
        self.assertEqual(rollout.targets.count(), 3)

    def test_execution_applies_to_all_locations(self):
        rollout = request_template_rollout(
            actor=self.owner, source_version=self.c.v1, scope=RolloutScope.ORGANIZATION
        )
        execute_rollout(rollout)
        rollout.refresh_from_db()
        self.assertEqual(rollout.state, RolloutState.COMPLETED)
        self.assertEqual(rollout.applied, 3)
        # Every location now has the checklist.
        for loc in (self.c.loc_a, self.c.loc_b, self.c.loc_loose):
            self.assertTrue(ChecklistTemplate.objects.filter(location=loc, name="Opening").exists())
            self.assertEqual(TemplateItem.objects.filter(checklist__location=loc).count(), 2)

    def test_a_locally_edited_location_is_recorded_as_diverged(self):
        rollout = request_template_rollout(
            actor=self.owner, source_version=self.c.v1, scope=RolloutScope.ORGANIZATION
        )
        execute_rollout(rollout)
        # Location A edits its imported item.
        item = TemplateItem.objects.get(checklist__location=self.c.loc_a, external_key="ice")
        item.title = "Ice wells (our wording)"
        item.save()
        # Roll the same version again.
        v2 = LibraryTemplateVersion.objects.create(
            organization=self.c.org, library=self.c.library, version=2, payload=PAYLOAD_V1
        )
        rollout2 = request_template_rollout(
            actor=self.owner, source_version=v2, scope=RolloutScope.ORGANIZATION
        )
        execute_rollout(rollout2)
        rollout2.refresh_from_db()

        target_a = rollout2.targets.get(location=self.c.loc_a)
        target_b = rollout2.targets.get(location=self.c.loc_b)
        self.assertEqual(target_a.state, RolloutTargetState.DIVERGED)
        self.assertIn("Ice wells (our wording)", target_a.diverged_items)
        self.assertEqual(target_b.state, RolloutTargetState.APPLIED)
        self.assertEqual(rollout2.state, RolloutState.COMPLETED)
        # The local edit survived.
        item.refresh_from_db()
        self.assertEqual(item.title, "Ice wells (our wording)")

    def test_rerun_leaves_applied_targets_alone(self):
        rollout = request_template_rollout(
            actor=self.owner, source_version=self.c.v1, scope=RolloutScope.ORGANIZATION
        )
        execute_rollout(rollout)
        first_applied_at = rollout.targets.first().applied_at
        execute_rollout(rollout)  # idempotent
        self.assertEqual(rollout.targets.first().applied_at, first_applied_at)

    def test_a_failing_location_makes_the_rollout_partial(self):
        rollout = request_template_rollout(
            actor=self.owner, source_version=self.c.v1, scope=RolloutScope.ORGANIZATION
        )
        real_import = __import__("shifts.services", fromlist=["import_library_template"]).import_library_template

        def _flaky(*, location, actor, source_version):
            if location == self.c.loc_loose:
                raise RuntimeError("simulated failure")
            return real_import(location=location, actor=actor, source_version=source_version)

        with patch("shifts.services.import_library_template", _flaky):
            execute_rollout(rollout)
        rollout.refresh_from_db()
        self.assertEqual(rollout.state, RolloutState.PARTIAL)
        self.assertEqual(rollout.failed, 1)
        self.assertEqual(rollout.applied, 2)
        self.assertEqual(
            rollout.targets.get(location=self.c.loc_loose).state, RolloutTargetState.FAILED
        )


class RegionRolloutTests(TestCase):
    def setUp(self):
        self.c = Chain("Reg")

    def test_region_rollout_targets_only_region_locations(self):
        area = self.c.area_manager()
        rollout = request_template_rollout(
            actor=area, source_version=self.c.v1, scope=RolloutScope.REGION, region=self.c.region
        )
        self.assertEqual(rollout.total, 2)
        located = set(rollout.targets.values_list("location_id", flat=True))
        self.assertEqual(located, {self.c.loc_a.id, self.c.loc_b.id})

    def test_region_scope_requires_a_region(self):
        from shifts.models import DomainError

        owner = self.c.owner()
        with self.assertRaises(DomainError):
            request_template_rollout(
                actor=owner, source_version=self.c.v1, scope=RolloutScope.REGION, region=None
            )


class AuthorizationTests(TestCase):
    def setUp(self):
        self.c = Chain("Auth")

    def test_area_manager_cannot_roll_out_org_wide(self):
        """Org scope touches the loose location, where an area manager has no
        access -- so it is refused, without a special-case check."""
        area = self.c.area_manager()
        with self.assertRaises(NotAMember):
            request_template_rollout(
                actor=area, source_version=self.c.v1, scope=RolloutScope.ORGANIZATION
            )
        self.assertEqual(TemplateRollout.objects.count(), 0)

    def test_area_manager_can_roll_out_their_region(self):
        area = self.c.area_manager()
        rollout = request_template_rollout(
            actor=area, source_version=self.c.v1, scope=RolloutScope.REGION, region=self.c.region
        )
        self.assertEqual(rollout.total, 2)

    def test_a_store_manager_cannot_roll_out_across_the_region(self):
        store = make_user("store@x.com")
        Membership.objects.create(
            organization=self.c.org, user=store, location=self.c.loc_a,
            capability_tier=CapabilityTier.MANAGER,
        )
        with self.assertRaises(NotAMember):
            request_template_rollout(
                actor=store, source_version=self.c.v1, scope=RolloutScope.REGION, region=self.c.region
            )

    def test_staff_cannot_roll_out(self):
        staff = make_user("staff@x.com")
        Membership.objects.create(
            organization=self.c.org, user=staff, location=self.c.loc_a,
            capability_tier=CapabilityTier.STAFF,
        )
        with self.assertRaises((InsufficientTier, NotAMember)):
            request_template_rollout(
                actor=staff, source_version=self.c.v1, scope=RolloutScope.ORGANIZATION
            )


class ApiTests(TestCase):
    def setUp(self):
        self.c = Chain("Api")
        self.owner = self.c.owner()

    def test_create_queues_a_rollout(self):
        self.assertTrue(self.client.login(username="owner@x.com", password="floor-pass-9871"))
        response = self.client.post(
            "/api/v1/rollouts/",
            data={"source_version": self.c.v1.id, "scope": RolloutScope.ORGANIZATION},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()["total"], 3)
        self.assertEqual(len(response.json()["targets"]), 3)

    def test_full_path_over_http_executes(self):
        self.assertTrue(self.client.login(username="owner@x.com", password="floor-pass-9871"))
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                "/api/v1/rollouts/",
                data={"source_version": self.c.v1.id, "scope": RolloutScope.ORGANIZATION},
                content_type="application/json",
            )
        rollout = TemplateRollout.objects.get(pk=response.json()["id"])
        self.assertEqual(rollout.state, RolloutState.COMPLETED)
        self.assertEqual(rollout.applied, 3)

    def test_list_requires_the_read_scope(self):
        request_template_rollout(
            actor=self.owner, source_version=self.c.v1, scope=RolloutScope.ORGANIZATION
        )
        _, wrong = issue_api_token(
            location=self.c.loc_a, owner=self.owner, name="t",
            scopes=[ApiScope.READ_TASKS], actor=self.owner,
        )
        self.assertEqual(
            self.client.get("/api/v1/rollouts/", HTTP_AUTHORIZATION=f"Bearer {wrong}").status_code,
            403,
        )
        _, right = issue_api_token(
            location=self.c.loc_a, owner=self.owner, name="t2",
            scopes=[ApiScope.READ_ROLLOUTS], actor=self.owner,
        )
        response = self.client.get("/api/v1/rollouts/", HTTP_AUTHORIZATION=f"Bearer {right}")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()["results"]), 1)

    def test_tenant_isolation(self):
        other = Chain("ApiOther")
        other_owner = other.owner("other@x.com")
        request_template_rollout(
            actor=self.owner, source_version=self.c.v1, scope=RolloutScope.ORGANIZATION
        )
        _, secret = issue_api_token(
            location=other.loc_a, owner=other_owner, name="t",
            scopes=[ApiScope.READ_ROLLOUTS], actor=other_owner,
        )
        response = self.client.get("/api/v1/rollouts/", HTTP_AUTHORIZATION=f"Bearer {secret}")
        self.assertEqual(response.json()["results"], [])


class WebTests(TestCase):
    def setUp(self):
        self.c = Chain("Web")
        self.c.owner("owner@x.com")

    def test_governance_page_renders(self):
        self.assertTrue(self.client.login(username="owner@x.com", password="floor-pass-9871"))
        response = self.client.get("/governance/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Corp SOP")

    def test_launch_and_detail(self):
        self.assertTrue(self.client.login(username="owner@x.com", password="floor-pass-9871"))
        with self.captureOnCommitCallbacks(execute=True):
            launched = self.client.post(
                "/rollouts/launch/",
                {"source_version": self.c.v1.id, "scope": RolloutScope.ORGANIZATION},
            )
        self.assertEqual(launched.status_code, 302)
        rollout = TemplateRollout.objects.get()
        detail = self.client.get(f"/rollouts/{rollout.id}/")
        self.assertEqual(detail.status_code, 200)
        self.assertContains(detail, "Per-location result")

    def test_another_tenants_rollout_is_404(self):
        other = Chain("WebOther")
        other_owner = other.owner("oo@x.com")
        rollout = request_template_rollout(
            actor=other_owner, source_version=other.v1, scope=RolloutScope.ORGANIZATION
        )
        self.assertTrue(self.client.login(username="owner@x.com", password="floor-pass-9871"))
        self.assertEqual(self.client.get(f"/rollouts/{rollout.id}/").status_code, 404)
