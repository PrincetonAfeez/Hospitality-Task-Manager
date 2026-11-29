"""Coverage for API surfaces, Celery task wrappers, and policies."""
from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from shifts.enums import (
    ApiScope,
    CapabilityTier,
    CorrectiveActionKind,
    Priority,
    SubscriptionStatus,
    TaskState,
)
from shifts.models import CorrectiveAction, Subscription, TaskInstance
from shifts.policies import (
    InsufficientTier,
    NotAMember,
    can_act_on_station,
    can_manage,
    can_own,
    can_see_task,
    effective_org_tier,
    effective_tier,
    membership_for,
    require_member,
    require_org_tier,
    require_tier,
    station_ids_for,
)
from shifts.services import (
    issue_api_token,
    materialize_shift_tasks,
    raise_corrective_action,
    start_task,
)
from shifts.tasks import (
    apply_retention_policies,
    close_billing_periods,
    drain_outbox,
    expand_recurring_rules,
    materialize_upcoming,
    run_dunning,
    send_daily_digests,
    sweep_certification_expiry,
    sweep_escalations,
    sweep_overdue,
    sync_subscription_seats_task,
)
from tests.factories import Tenant, make_user


class PolicyUnitTests(TestCase):
    def setUp(self):
        self.t = Tenant("Pol")
        self.owner = self.t.member("own@pol.com", CapabilityTier.OWNER)
        self.manager = self.t.member("mgr@pol.com", CapabilityTier.MANAGER)
        self.staff = self.t.member("staff@pol.com", CapabilityTier.STAFF, stations=[self.t.bar])
        self.t.item("Bar task", stations=[self.t.bar])
        self.t.item("Kitchen task", stations=[self.t.kitchen])
        materialize_shift_tasks(self.t.shift)

    def test_membership_and_tiers(self):
        self.assertIsNotNone(membership_for(self.staff, self.t.location))
        self.assertEqual(effective_tier(self.owner, self.t.location), CapabilityTier.OWNER)
        self.assertTrue(can_manage(self.manager, self.t.location))
        self.assertTrue(can_own(self.owner, self.t.location))
        self.assertFalse(can_own(self.staff, self.t.location))
        self.assertEqual(effective_org_tier(self.owner, self.t.org), CapabilityTier.OWNER)

    def test_require_member_and_tier(self):
        require_member(self.staff, self.t.location)
        require_tier(self.manager, self.t.location, CapabilityTier.MANAGER)
        with self.assertRaises(InsufficientTier):
            require_tier(self.staff, self.t.location, CapabilityTier.MANAGER)
        stranger = make_user("stranger@pol.com")
        with self.assertRaises(NotAMember):
            require_member(stranger, self.t.location)

    def test_require_org_tier(self):
        require_org_tier(self.owner, self.t.org, CapabilityTier.OWNER)
        with self.assertRaises(InsufficientTier):
            require_org_tier(self.staff, self.t.org, CapabilityTier.OWNER)

    def test_station_scoping(self):
        self.assertEqual(station_ids_for(self.staff, self.t.location), {self.t.bar.id})
        bar_task = TaskInstance.objects.filter(shift=self.t.shift, title="Bar task").first()
        kit_task = TaskInstance.objects.filter(shift=self.t.shift, title="Kitchen task").first()
        self.assertTrue(can_see_task(self.staff, bar_task))
        self.assertFalse(can_see_task(self.staff, kit_task))
        self.assertTrue(can_see_task(self.manager, kit_task))
        self.assertTrue(can_act_on_station(self.staff, self.t.location, self.t.bar))
        self.assertFalse(can_act_on_station(self.staff, self.t.location, self.t.kitchen))

    def test_inactive_location_blocks(self):
        self.t.location.is_active = False
        self.t.location.save(update_fields=["is_active"])
        self.assertIsNone(effective_tier(self.owner, self.t.location))


class ApiCoverageTests(TestCase):
    def setUp(self):
        self.t = Tenant("ApiCov")
        self.owner = self.t.member("own@api.com", CapabilityTier.OWNER)
        self.manager = self.t.member("mgr@api.com", CapabilityTier.MANAGER)
        self.t.item("Task")
        materialize_shift_tasks(self.t.shift)
        self.task = self.t.shift.tasks.first()

    def test_locations_list_and_dashboard(self):
        self.client.force_login(self.owner)
        resp = self.client.get("/api/v1/locations/")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(any(r["id"] == self.t.location.id for r in resp.json()["results"]))
        resp = self.client.get(f"/api/v1/locations/{self.t.location.id}/dashboard/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["location"]["id"], self.t.location.id)

    def test_task_lifecycle_via_api(self):
        self.client.force_login(self.owner)
        resp = self.client.post(f"/api/v1/tasks/{self.task.id}/start/")
        self.assertEqual(resp.status_code, 200)
        self.task.refresh_from_db()
        self.assertEqual(self.task.state, TaskState.IN_PROGRESS)

    def test_manager_log_create(self):
        self.client.force_login(self.manager)
        resp = self.client.post(
            "/api/v1/manager-log/",
            data={
                "shift": self.t.shift.id,
                "category": "note",
                "severity": Priority.MEDIUM,
                "body": "Walk-in fridge noisy",
                "carry_forward": False,
            },
            content_type="application/json",
        )
        self.assertIn(resp.status_code, (200, 201))

    def test_corrective_action_create_and_start(self):
        self.client.force_login(self.manager)
        resp = self.client.post(
            "/api/v1/corrective-actions/",
            data={
                "location": self.t.location.id,
                "title": "Fix cooler",
                "kind": CorrectiveActionKind.GENERAL,
                "severity": Priority.HIGH,
                "description": "Door seal",
            },
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 201)
        capa_id = resp.json()["id"]
        resp = self.client.post(f"/api/v1/corrective-actions/{capa_id}/start/")
        self.assertEqual(resp.status_code, 200)

    def test_token_scope_enforced(self):
        _, secret = issue_api_token(
            location=self.t.location,
            owner=self.owner,
            name="read-only",
            scopes=[ApiScope.READ_TASKS],
            actor=self.owner,
        )
        resp = self.client.post(
            f"/api/v1/tasks/{self.task.id}/start/",
            HTTP_AUTHORIZATION=f"Bearer {secret}",
        )
        self.assertEqual(resp.status_code, 403)

    def test_notifications_list(self):
        self.client.force_login(self.owner)
        resp = self.client.get("/api/v1/notifications/")
        self.assertEqual(resp.status_code, 200)


class CeleryTaskWrapperTests(TestCase):
    def test_sweep_and_materialize_wrappers(self):
        t = Tenant("CelWrap")
        t.item("X")
        materialize_shift_tasks(t.shift)
        self.assertIsInstance(sweep_overdue(), dict)
        self.assertIsInstance(materialize_upcoming(), dict)
        self.assertIsInstance(expand_recurring_rules(), dict)
        self.assertIsInstance(drain_outbox(), dict)
        self.assertIsInstance(sweep_escalations(), dict)
        self.assertIsInstance(sweep_certification_expiry(), dict)
        self.assertIsInstance(send_daily_digests(), dict)
        self.assertIsInstance(close_billing_periods(), dict)
        self.assertIsInstance(run_dunning(), dict)
        self.assertIsInstance(apply_retention_policies(), dict)

    def test_seat_sync_task_missing_sub(self):
        self.assertEqual(sync_subscription_seats_task.run(999999), {"skipped": "missing"})

    def test_seat_sync_task_noop_for_fake_gateway(self):
        t = Tenant("SeatTask")
        sub = Subscription.objects.create(
            organization=t.org,
            plan="pro",
            status=SubscriptionStatus.ACTIVE,
            gateway_subscription_id="sub_x",
        )
        self.assertEqual(sync_subscription_seats_task.run(sub.pk), {"synced": sub.pk})


class ViewsCoverageTests(TestCase):
    def setUp(self):
        self.t = Tenant("ViewCov")
        self.owner = self.t.member("own@view.com", CapabilityTier.OWNER)
        self.manager = self.t.member("mgr@view.com", CapabilityTier.MANAGER)
        self.t.item("Task")
        materialize_shift_tasks(self.t.shift)

    def test_dashboard_and_team(self):
        self.client.force_login(self.manager)
        resp = self.client.get(
            reverse("shift_dashboard_location", kwargs={"location_id": self.t.location.id})
        )
        self.assertEqual(resp.status_code, 200)
        resp = self.client.get(
            reverse("team_location", kwargs={"location_id": self.t.location.id})
        )
        self.assertEqual(resp.status_code, 200)

    def test_setup_and_privacy_terms(self):
        self.client.force_login(self.owner)
        resp = self.client.get(reverse("setup_location", kwargs={"location_id": self.t.location.id}))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.client.get(reverse("privacy")).status_code, 200)
        self.assertEqual(self.client.get(reverse("terms")).status_code, 200)

    def test_scorecard(self):
        self.client.force_login(self.manager)
        resp = self.client.get(
            reverse("scorecard", kwargs={"location_id": self.t.location.id})
        )
        self.assertEqual(resp.status_code, 200)

    def test_notification_settings(self):
        self.client.force_login(self.owner)
        resp = self.client.get(reverse("notification_settings"))
        self.assertEqual(resp.status_code, 200)
        resp = self.client.post(
            reverse("notification_settings"),
            {"daily_digest": "on", "email_immediate": "on"},
        )
        self.assertEqual(resp.status_code, 302)

    def test_create_log_and_86(self):
        self.client.force_login(self.manager)
        resp = self.client.post(
            reverse("create_log", kwargs={"shift_id": self.t.shift.id}),
            {
                "category": "note",
                "severity": Priority.LOW,
                "body": "Something for next shift",
            },
        )
        self.assertEqual(resp.status_code, 302)
        resp = self.client.post(
            reverse("update_86", kwargs={"shift_id": self.t.shift.id}),
            {"item_name": "Oysters", "state": "86ed", "reason": "Sold out"},
        )
        self.assertEqual(resp.status_code, 302)

    def test_billing_webhook_bad_signature(self):
        resp = self.client.post(
            reverse("billing_webhook"),
            data=b'{"id":"evt_x","type":"x"}',
            content_type="application/json",
            HTTP_X_SIGNATURE="bad",
        )
        self.assertEqual(resp.status_code, 400)

    def test_healthz(self):
        resp = self.client.get("/healthz")
        self.assertIn(resp.status_code, (200, 503))
