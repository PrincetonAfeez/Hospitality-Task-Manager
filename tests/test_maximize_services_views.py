"""Maximize coverage: market services, API, views, forms, models."""
from __future__ import annotations

from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from shifts.enums import (
    ApiScope,
    CapabilityTier,
    ImportSource,
    IntegrationStatus,
    RunState,
)
from shifts.forms import LaborIntegrationForm, NotificationPreferenceForm, SignupForm
from shifts.models import (
    DomainError,
    ImportRun,
    IntegrationConnection,
    PushSubscription,
    RosterAssignment,
)
from shifts.services import (
    covers_snapshot_for,
    export_tenant,
    issue_api_token,
    notification_preference_for,
    on_duty_for,
    register_push_subscription,
    send_weekly_owner_emails,
    signup_restaurant,
    sync_labor_roster,
    upsert_integration,
)
from shifts.tasks import deliver_email, send_weekly_owner_emails as weekly_task
from tests.factories import Tenant, make_user


@override_settings(LABOR_USE_FAKE=True)
class MarketServiceTests(TestCase):
    def setUp(self):
        self.t = Tenant("MktSvc")
        self.owner = self.t.member("own@mktsvc.com", CapabilityTier.OWNER)
        self.owner.email = "own@mktsvc.com"
        self.owner.save(update_fields=["email"])

    def test_covers_snapshot_none_and_populated(self):
        self.assertIsNone(covers_snapshot_for(self.t.location))
        ImportRun.objects.create(
            organization=self.t.org,
            location=self.t.location,
            source=ImportSource.RESERVATIONS,
            status=RunState.SUCCEEDED,
            idempotency_key="cov-1",
            raw_snapshot={
                "rows": [
                    {"covers": 4, "sales": "12.5"},
                    {"party_size": 2, "total": 8},
                    "skip-me",
                ]
            },
            rows_read=3,
            rows_applied=3,
            created_by=self.owner,
        )
        snap = covers_snapshot_for(self.t.location)
        self.assertEqual(snap["source"], ImportSource.RESERVATIONS)
        self.assertEqual(snap["covers"], 6)
        self.assertEqual(snap["sales"], 20.5)

    def test_register_push_and_str(self):
        with self.assertRaises(DomainError):
            register_push_subscription(user=self.owner, endpoint="", p256dh="x", auth="y")
        with patch(
            "shifts.webhooks._resolve",
            return_value=[(None, None, None, None, ("93.184.216.34", 443))],
        ):
            sub = register_push_subscription(
                user=self.owner,
                endpoint="https://push.example/abc",
                p256dh="p256",
                auth="authk",
                user_agent="TestAgent",
            )
            self.assertIn("endpoint", sub.as_subscription_info())
            self.assertIn("push", str(sub))
            # re-register same endpoint updates
            sub2 = register_push_subscription(
                user=self.owner,
                endpoint="https://push.example/abc",
                p256dh="p256b",
                auth="auth2",
            )
        self.assertEqual(sub.pk, sub2.pk)
        self.assertEqual(PushSubscription.objects.filter(user=self.owner).count(), 1)

    def test_upsert_unknown_and_sync_without_connection(self):
        with self.assertRaises(DomainError):
            upsert_integration(
                location=self.t.location,
                actor=self.owner,
                provider="homebase",
            )
        with self.assertRaises(DomainError):
            sync_labor_roster(
                location=self.t.location,
                actor=self.owner,
                provider="seven_shifts",
            )

    def test_weekly_email_with_and_without_owner(self):
        with patch("shifts.services._send_email", return_value=True) as send:
            self.assertGreaterEqual(send_weekly_owner_emails(), 1)
            self.assertTrue(send.called)
        Tenant("NoMail")  # org without owner email — must not crash
        with patch("shifts.services._send_email", return_value=True):
            send_weekly_owner_emails()

    def test_weekly_task_wrapper(self):
        with patch("shifts.services.send_weekly_owner_emails", return_value=2):
            self.assertEqual(weekly_task.run(), {"sent": 2})

    def test_roster_str_after_sync(self):
        sync_labor_roster(location=self.t.location, actor=self.owner, provider="fake")
        row = RosterAssignment.objects.filter(location=self.t.location).first()
        self.assertIsNotNone(row)
        self.assertIn(row.employee_name, str(row))
        self.assertTrue(on_duty_for(self.t.location))

    def test_export_tenant_includes_integrations_shape(self):
        upsert_integration(
            location=self.t.location,
            actor=self.owner,
            provider="sling",
            config={"organization_id": "1"},
            secrets={"api_key": "k"},
        )
        data = export_tenant(self.t.org)
        self.assertIn("integrations", data)
        self.assertTrue(any(i["provider"] == "sling" for i in data["integrations"]))


@override_settings(LABOR_USE_FAKE=True)
class MarketAPIViewFormTests(TestCase):
    def setUp(self):
        self.t = Tenant("MktAPI")
        self.owner = self.t.member("own@mktapi.com", CapabilityTier.OWNER)
        self.staff = self.t.member("staff@mktapi.com", CapabilityTier.STAFF)
        self.token, self.secret = issue_api_token(
            location=self.t.location,
            owner=self.owner,
            name="max",
            scopes=[
                ApiScope.READ_LABOR,
                ApiScope.WRITE_LABOR,
                ApiScope.READ_INTEGRATIONS,
                ApiScope.WRITE_INTEGRATIONS,
                ApiScope.READ_NOTIFICATIONS,
                ApiScope.WRITE_NOTIFICATIONS,
            ],
            actor=self.owner,
        )
        self.auth = {"HTTP_AUTHORIZATION": f"Bearer {self.secret}"}

    def test_push_subscribe_api(self):
        resp = self.client.post(
            "/api/v1/notifications/push-subscribe/",
            data={
                "endpoint": "https://fcm.googleapis.com/fcm/send/xyz",
                "p256dh": "pk",
                "auth": "ak",
            },
            content_type="application/json",
            **self.auth,
        )
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertTrue(
            PushSubscription.objects.filter(endpoint__contains="xyz").exists()
        )

    def test_integration_destroy_and_sync_endpoint(self):
        create = self.client.post(
            "/api/v1/integrations/",
            data={
                "location_id": self.t.location.id,
                "provider": "wheniwork",
                "config": {"location_id": "1"},
                "secrets": {"api_key": "k"},
            },
            content_type="application/json",
            **self.auth,
        )
        self.assertEqual(create.status_code, 201, create.content)
        conn_id = create.json()["id"]
        sync = self.client.post(
            f"/api/v1/integrations/{conn_id}/sync/",
            data={"window_hours": 12},
            content_type="application/json",
            **self.auth,
        )
        self.assertEqual(sync.status_code, 200, sync.content)
        bad = self.client.post(
            f"/api/v1/integrations/{conn_id}/sync/",
            data={"window_hours": "nope"},
            content_type="application/json",
            **self.auth,
        )
        self.assertEqual(bad.status_code, 400)
        delete = self.client.delete(f"/api/v1/integrations/{conn_id}/", **self.auth)
        self.assertEqual(delete.status_code, 204)

    def test_staff_session_cannot_open_integrations(self):
        self.client.force_login(self.staff)
        resp = self.client.get(f"/locations/{self.t.location.id}/integrations/")
        self.assertIn(resp.status_code, (403, 302))

    def test_region_rollup_and_integrations_pages(self):
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get("/regions/").status_code, 200)
        self.assertEqual(
            self.client.get(f"/locations/{self.t.location.id}/integrations/").status_code,
            200,
        )
        dash = self.client.get(f"/locations/{self.t.location.id}/")
        self.assertEqual(dash.status_code, 200)

    def test_notification_settings_roundtrip(self):
        self.client.force_login(self.owner)
        get = self.client.get("/settings/notifications/")
        self.assertEqual(get.status_code, 200)
        pref = notification_preference_for(self.owner)
        post = self.client.post(
            "/settings/notifications/",
            {
                "daily_digest": "on",
                "email_immediate": "on",
                "sms_immediate": "on",
                "push_immediate": "on",
                "phone_number": "+15557654321",
            },
        )
        self.assertEqual(post.status_code, 302)
        pref.refresh_from_db()
        self.assertTrue(pref.sms_immediate)
        self.assertEqual(pref.phone_number, "+15557654321")

    def test_signup_with_industry_pack(self):
        owner, org, loc = signup_restaurant(
            email="pack@bar.com",
            password="a-strong-password-99",
            restaurant_name="Pack Bar",
            timezone_name="America/Los_Angeles",
            industry_pack="bar",
        )
        self.assertTrue(owner.pk)
        from shifts.models import TemplateItem

        titles = set(
            TemplateItem.objects.filter(organization=org).values_list("title", flat=True)
        )
        self.assertIn("Ice wells filled", titles)

    def test_forms(self):
        form = LaborIntegrationForm(
            data={
                "provider": "seven_shifts",
                "api_key": "secret-key",
                "company_id": "c1",
            }
        )
        self.assertTrue(form.is_valid(), form.errors)
        pref = notification_preference_for(self.owner)
        nform = NotificationPreferenceForm(
            data={
                "daily_digest": True,
                "email_immediate": False,
                "sms_immediate": False,
                "push_immediate": True,
                "phone_number": "",
            },
            instance=pref,
        )
        self.assertTrue(nform.is_valid(), nform.errors)
        sform = SignupForm(
            data={
                "restaurant_name": "Cafe X",
                "email": "newcafe@x.com",
                "password": "a-strong-password-99",
                "timezone_name": "America/Los_Angeles",
                "industry_pack": "cafe",
            }
        )
        self.assertTrue(sform.is_valid(), sform.errors)
        self.assertEqual(sform.cleaned_data["industry_pack"], "cafe")

    def test_deliver_email_task(self):
        with patch.object(
            type(MagicMock()), "send", create=True
        ):
            pass
        with patch("shifts.tasks.EmailMessage") as EM:
            msg = MagicMock()
            EM.return_value = msg
            result = deliver_email.run("subj", "body", ["a@b.com"])
            self.assertEqual(result, {"sent": ["a@b.com"]})
            msg.send.assert_called_once()


class IntegrationConnectionModelTests(TestCase):
    def test_secrets_roundtrip_and_str(self):
        t = Tenant("ConnM")
        owner = t.member("o@conn.com", CapabilityTier.OWNER)
        conn = upsert_integration(
            location=t.location,
            actor=owner,
            provider="hotschedules",
            config={"store_id": "1"},
            secrets={"api_key": "sekrit"},
        )
        self.assertEqual(conn.secrets().get("api_key"), "sekrit")
        self.assertIn("hotschedules", str(conn))
        self.assertEqual(conn.status, IntegrationStatus.CONNECTED)
