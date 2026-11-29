"""Deep coverage for remaining high-traffic service, API, AI, and model paths."""
from __future__ import annotations

from unittest.mock import patch

from django.contrib.admin.sites import AdminSite
from django.test import RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone

from shifts.ai import FakeLLM, get_llm
from shifts.enums import (
    CapabilityTier,
    CorrectiveActionKind,
    CorrectiveActionState,
    Priority,
    ShiftState,
    SubscriptionStatus,
    TaskState,
)
from shifts.models import (
    DomainError,
    OrganizationMembership,
    Region,
    RegionMembership,
    Subscription,
)
from shifts.services import (
    assign_corrective_action,
    cancel_corrective_action,
    materialize_shift_tasks,
    raise_corrective_action,
    record_certification,
    resolve_corrective_action,
    signup_restaurant,
    skip_task,
    start_corrective_action,
    transition_shift,
    verify_corrective_action,
)
from tests.factories import Tenant, make_user


class FakeLLMTests(TestCase):
    def test_clean_handoff_summary(self):
        text = FakeLLM().summarize_shift(
            {
                "location": "Bar",
                "business_date": "2026-07-20",
                "tasks": [{"state": "completed"}, {"state": "pending"}],
                "outstanding_blockers": [],
                "incidents": [],
                "active_86": [],
                "carry_forward": [],
            }
        )
        self.assertIn("1 of 2 tasks", text)
        self.assertIn("clean handoff", text.lower())

    def test_busy_handoff_summary(self):
        text = FakeLLM().summarize_shift(
            {
                "location": "Bar",
                "business_date": "2026-07-20",
                "tasks": [{"state": "pending"}],
                "outstanding_blockers": [{"title": "Ice"}],
                "incidents": [{"summary": "Spill"}],
                "active_86": [{"item_name": "Oysters"}],
                "carry_forward": [{"body": "Call plumber"}],
            }
        )
        self.assertIn("blocking", text.lower())
        self.assertIn("Oysters", text)
        self.assertIn("Spill", text)

    def test_get_llm_defaults_to_fake(self):
        self.assertIsInstance(get_llm(), FakeLLM)


class ShiftLifecycleDeepTests(TestCase):
    def setUp(self):
        self.t = Tenant("DeepShift")
        self.mgr = self.t.member("mgr@deep.com", CapabilityTier.MANAGER)
        self.t.item("Prep", blocks_phase_exit=True)
        materialize_shift_tasks(self.t.shift)
        self.task = self.t.shift.tasks.first()

    def test_force_open_then_close_out(self):
        transition_shift(self.t.shift, "start_opening", actor=self.mgr)
        with self.assertRaises(DomainError):
            transition_shift(self.t.shift, "open_service", actor=self.mgr)
        transition_shift(
            self.t.shift, "force_open", actor=self.mgr, reason="Guests waiting at door"
        )
        self.t.shift.refresh_from_db()
        self.assertEqual(self.t.shift.state, ShiftState.OPEN)
        transition_shift(self.t.shift, "start_closing", actor=self.mgr)
        skip_task(self.task, "Closing early", actor=self.mgr)
        # Closing-phase blocker was opening-phase; close_out may still need closing tasks.
        transition_shift(
            self.t.shift, "force_close", actor=self.mgr, reason="End of service early"
        )
        self.t.shift.refresh_from_db()
        self.assertEqual(self.t.shift.state, ShiftState.CLOSED)

    def test_cancel_scheduled_shift(self):
        transition_shift(
            self.t.shift, "cancel", actor=self.mgr, reason="Weather closure tonight"
        )
        self.t.shift.refresh_from_db()
        self.assertEqual(self.t.shift.state, ShiftState.CANCELLED)

    def test_unknown_transition_rejected(self):
        with self.assertRaises(DomainError):
            transition_shift(self.t.shift, "teleport", actor=self.mgr)


class CapaLifecycleDeepTests(TestCase):
    def setUp(self):
        self.t = Tenant("DeepCapa")
        self.mgr = self.t.member("mgr@capa.com", CapabilityTier.MANAGER)
        self.other = self.t.member("other@capa.com", CapabilityTier.MANAGER)
        self.staff = self.t.member("staff@capa.com", CapabilityTier.STAFF)

    def test_raise_assign_start_resolve_verify(self):
        capa = raise_corrective_action(
            location=self.t.location,
            actor=self.mgr,
            title="Broken gasket",
            kind=CorrectiveActionKind.EQUIPMENT,
            severity=Priority.HIGH,
            description="Walk-in door",
        )
        assign_corrective_action(capa, self.staff, actor=self.mgr)
        capa = start_corrective_action(capa, actor=self.staff)
        self.assertEqual(capa.state, CorrectiveActionState.IN_PROGRESS)
        capa = resolve_corrective_action(
            capa, root_cause="Worn seal", notes="Replaced", actor=self.staff
        )  # keyword-only root_cause
        capa = verify_corrective_action(capa, actor=self.other)
        self.assertEqual(capa.state, CorrectiveActionState.VERIFIED)

    def test_cancel_open_capa(self):
        capa = raise_corrective_action(
            location=self.t.location,
            actor=self.mgr,
            title="Duplicate",
            kind=CorrectiveActionKind.GENERAL,
            severity=Priority.LOW,
        )
        cancel_corrective_action(capa, reason="Opened by mistake today", actor=self.mgr)
        capa.refresh_from_db()
        self.assertEqual(capa.state, CorrectiveActionState.CANCELLED)


class ApiTaskLifecycleDeepTests(TestCase):
    def setUp(self):
        self.t = Tenant("ApiDeep")
        self.mgr = self.t.member("mgr@apideep.com", CapabilityTier.MANAGER)
        self.t.item("Task", requires_verification=True)
        materialize_shift_tasks(self.t.shift)
        self.task = self.t.shift.tasks.first()
        self.client.force_login(self.mgr)

    def test_complete_verify_via_api(self):
        self.assertEqual(self.client.post(f"/api/v1/tasks/{self.task.id}/start/").status_code, 200)
        self.assertEqual(self.client.post(f"/api/v1/tasks/{self.task.id}/complete/").status_code, 200)
        self.task.refresh_from_db()
        self.assertEqual(self.task.state, TaskState.COMPLETED)
        self.assertEqual(self.client.post(f"/api/v1/tasks/{self.task.id}/verify/").status_code, 200)
        self.task.refresh_from_db()
        self.assertEqual(self.task.state, TaskState.VERIFIED)

    def test_skip_and_reopen_via_api(self):
        resp = self.client.post(
            f"/api/v1/tasks/{self.task.id}/skip/",
            data={"reason": "No time left tonight"},
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        resp = self.client.post(
            f"/api/v1/tasks/{self.task.id}/reopen/",
            data={"reason": "Still needs doing tonight"},
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        self.task.refresh_from_db()
        self.assertEqual(self.task.state, TaskState.REOPENED)

    def test_tasks_filtered_by_shift(self):
        resp = self.client.get(f"/api/v1/tasks/?shift={self.t.shift.id}")
        self.assertEqual(resp.status_code, 200)
        ids = {row["id"] for row in resp.json()["results"]}
        self.assertIn(self.task.id, ids)

    def test_capa_resolve_via_api(self):
        capa = raise_corrective_action(
            location=self.t.location,
            actor=self.mgr,
            title="API CAPA",
            kind=CorrectiveActionKind.GENERAL,
            severity=Priority.MEDIUM,
        )
        self.client.post(f"/api/v1/corrective-actions/{capa.id}/start/")
        resp = self.client.post(
            f"/api/v1/corrective-actions/{capa.id}/resolve/",
            data={"root_cause": "Training gap found", "notes": "Retrained"},
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)


class SignupAndCertDeepTests(TestCase):
    def test_signup_restaurant(self):
        user, org, location = signup_restaurant(
            email="brandnew@deep.com",
            password="a-strong-password-99",
            restaurant_name="Deep Cafe",
            timezone_name="America/New_York",
            owner_name="Ada",
        )
        self.assertEqual(org.name, "Deep Cafe")
        self.assertEqual(location.timezone, "America/New_York")
        self.assertTrue(user.check_password("a-strong-password-99"))

    def test_record_certification(self):
        from shifts.models import CertificationType

        t = Tenant("CertDeep")
        owner = t.member("own@certdeep.com", CapabilityTier.OWNER)
        staff = t.member("staff@certdeep.com", CapabilityTier.STAFF)
        ctype = CertificationType.objects.create(
            organization=t.org, name="Food handler", is_required=True, validity_days=365
        )
        cert = record_certification(
            organization=t.org,
            actor=owner,
            user=staff,
            certification_type=ctype,
            issued_at=timezone.localdate(),
        )
        self.assertTrue(cert.pk)
        self.assertIsNotNone(cert.expires_at)


class SeatSignalDeepTests(TestCase):
    def test_membership_save_triggers_seat_sync(self):
        t = Tenant("SeatSig")
        Subscription.objects.create(
            organization=t.org,
            plan="pro",
            status=SubscriptionStatus.ACTIVE,
            gateway_subscription_id="sub_sig",
        )
        with patch("shifts.services.sync_subscription_seats") as sync:
            t.member("new@seatsig.com", CapabilityTier.STAFF)
            sync.assert_called()

    def test_org_and_region_membership_signals(self):
        t = Tenant("SeatOrg")
        Subscription.objects.create(
            organization=t.org, plan="pro", status=SubscriptionStatus.ACTIVE
        )
        user = make_user("reg@seat.org")
        with patch("shifts.services.sync_subscription_seats") as sync:
            OrganizationMembership.objects.create(
                organization=t.org, user=user, capability_tier=CapabilityTier.MANAGER
            )
            sync.assert_called()
            sync.reset_mock()
            region = Region.objects.create(organization=t.org, name="West")
            RegionMembership.objects.create(
                region=region, user=user, capability_tier=CapabilityTier.MANAGER
            )
            sync.assert_called()


class AdminCoverageDeepTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.superuser = make_user("admin@deep.com")
        self.superuser.is_staff = True
        self.superuser.is_superuser = True
        self.superuser.save()
        self.t = Tenant("AdminDeep")
        Subscription.objects.create(
            organization=self.t.org, plan="pro", status=SubscriptionStatus.ACTIVE
        )

    def test_subscription_admin_has_add_permission_for_superuser(self):
        from shifts.admin import SubscriptionAdmin
        from shifts.models import Subscription as SubModel

        admin = SubscriptionAdmin(SubModel, AdminSite())
        req = self.factory.get("/admin/")
        req.user = self.superuser
        self.assertTrue(admin.has_add_permission(req))

    def test_plan_admin_superuser_only(self):
        from shifts.admin import PlanAdmin
        from shifts.models import Plan

        admin = PlanAdmin(Plan, AdminSite())
        req = self.factory.get("/admin/")
        req.user = self.superuser
        self.assertTrue(admin.has_module_permission(req))
        staff = make_user("staffadmin@deep.com")
        staff.is_staff = True
        staff.save()
        req.user = staff
        self.assertFalse(admin.has_module_permission(req))


class ViewsDeepTests(TestCase):
    def setUp(self):
        self.t = Tenant("ViewDeep")
        self.owner = self.t.member("own@viewdeep.com", CapabilityTier.OWNER)
        self.mgr = self.t.member("mgr@viewdeep.com", CapabilityTier.MANAGER)
        self.t.item("Task")
        materialize_shift_tasks(self.t.shift)

    def test_readyz_and_service_worker(self):
        self.assertIn(self.client.get("/readyz").status_code, (200, 503))
        resp = self.client.get("/sw.js")
        self.assertIn(resp.status_code, (200, 404))

    def test_signup_get(self):
        resp = self.client.get(reverse("signup"))
        self.assertEqual(resp.status_code, 200)

    def test_billing_page(self):
        self.client.force_login(self.owner)
        resp = self.client.get(reverse("billing"))
        self.assertIn(resp.status_code, (200, 302))

    def test_shift_action_start_opening(self):
        self.client.force_login(self.mgr)
        resp = self.client.post(
            reverse(
                "shift_action",
                kwargs={"shift_id": self.t.shift.id, "action": "start_opening"},
            ),
            {},
        )
        self.assertEqual(resp.status_code, 302)
        self.t.shift.refresh_from_db()
        self.assertEqual(self.t.shift.state, ShiftState.OPENING)

    def test_task_action_start(self):
        self.client.force_login(self.mgr)
        task = self.t.shift.tasks.first()
        resp = self.client.post(
            reverse("task_action", kwargs={"task_id": task.id, "action": "start"}),
            {},
        )
        self.assertEqual(resp.status_code, 302)
        task.refresh_from_db()
        self.assertEqual(task.state, TaskState.IN_PROGRESS)


class OfflineReplayDeepTests(TestCase):
    def setUp(self):
        self.t = Tenant("Offline")
        self.mgr = self.t.member("mgr@off.com", CapabilityTier.MANAGER)
        self.t.item("Task")
        materialize_shift_tasks(self.t.shift)
        self.task = self.t.shift.tasks.first()
        self.client.force_login(self.mgr)

    def test_replay_start_task(self):
        payload = {
            "mutations": [
                {
                    "idempotency_key": "m-1",
                    "action": "start",
                    "task_id": self.task.id,
                    "location_id": self.t.location.id,
                    "payload": {},
                }
            ]
        }
        resp = self.client.post(
            "/api/v1/offline/replay/",
            data=payload,
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["results"][0]["status"], "applied")
        self.task.refresh_from_db()
        self.assertEqual(self.task.state, TaskState.IN_PROGRESS)
