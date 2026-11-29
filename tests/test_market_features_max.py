"""Market-ready features: labor gateways, notify channels, integrations, views."""
from __future__ import annotations

import io
import json
import urllib.error
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, TestCase, override_settings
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
from shifts.industry_packs import INDUSTRY_PACKS, pack_choices, resolve_pack
from shifts.labor import (
    FakeLaborGateway,
    HotSchedulesGateway,
    LaborError,
    SevenShiftsGateway,
    SlingGateway,
    WhenIWorkGateway,
    _HttpLaborGateway,
    get_labor_gateway,
    list_labor_providers,
)
from shifts.models import (
    DomainError,
    ImportRun,
    IntegrationConnection,
    PushSubscription,
    RosterAssignment,
    TemplateItem,
)
from shifts.notify_channels import NotifyChannelError, send_sms, send_web_push
from shifts.services import (
    covers_snapshot_for,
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


class IndustryPackTests(SimpleTestCase):
    def test_pack_choices_excludes_default(self):
        keys = {k for k, _ in pack_choices()}
        self.assertNotIn("default", keys)
        self.assertIn("bar", keys)

    def test_resolve_pack_each_and_unknown(self):
        for key in ("full_service", "bar", "qsr", "cafe", "default"):
            pack = resolve_pack(key)
            self.assertEqual(pack["label"], INDUSTRY_PACKS[key]["label"])
        self.assertIs(resolve_pack("nope"), INDUSTRY_PACKS["default"])
        self.assertIs(resolve_pack(None), INDUSTRY_PACKS["default"])


class NotifyChannelTests(SimpleTestCase):
    def test_sms_empty_and_fake(self):
        self.assertFalse(send_sms(to="", body="hi"))
        self.assertFalse(send_sms(to="+1", body=""))
        with override_settings(SMS_BACKEND="fake"):
            self.assertTrue(send_sms(to="+15551234567", body="hello"))

    @override_settings(
        SMS_BACKEND="twilio",
        TWILIO_ACCOUNT_SID="",
        TWILIO_AUTH_TOKEN="",
        TWILIO_FROM_NUMBER="",
    )
    def test_twilio_missing_creds(self):
        with self.assertRaises(NotifyChannelError):
            send_sms(to="+15551234567", body="x")

    @override_settings(
        SMS_BACKEND="twilio",
        TWILIO_ACCOUNT_SID="ACxxx",
        TWILIO_AUTH_TOKEN="tok",
        TWILIO_FROM_NUMBER="+15550001111",
    )
    def test_twilio_success_and_http_error(self):
        resp = MagicMock(status=201)
        resp.__enter__ = lambda s: s
        resp.__exit__ = MagicMock(return_value=False)
        with patch("shifts.notify_channels.urllib.request.urlopen", return_value=resp):
            self.assertTrue(send_sms(to="+15551234567", body="ping"))
        err = urllib.error.HTTPError(
            "https://api.twilio.com", 400, "bad", hdrs=None, fp=io.BytesIO(b"nope")
        )
        with patch("shifts.notify_channels.urllib.request.urlopen", side_effect=err):
            with self.assertRaises(NotifyChannelError):
                send_sms(to="+15551234567", body="ping")

    def test_web_push_paths(self):
        self.assertFalse(send_web_push(subscription={}, title="t", body="b"))
        with override_settings(WEB_PUSH_VAPID_PRIVATE_KEY=""):
            self.assertTrue(
                send_web_push(
                    subscription={"endpoint": "https://push.example/x", "keys": {}},
                    title="Alert",
                    body="Body",
                )
            )
        real_import = __import__

        def fake_import(name, *args, **kwargs):
            if name == "pywebpush":
                raise ImportError("missing")
            return real_import(name, *args, **kwargs)

        with override_settings(WEB_PUSH_VAPID_PRIVATE_KEY="secret"):
            with patch("builtins.__import__", side_effect=fake_import):
                self.assertFalse(
                    send_web_push(
                        subscription={"endpoint": "https://push.example/x", "keys": {"p256dh": "a", "auth": "b"}},
                        title="t",
                        body="b",
                    )
                )
        mock_mod = MagicMock()
        mock_mod.webpush = MagicMock()
        with override_settings(WEB_PUSH_VAPID_PRIVATE_KEY="secret"):
            with patch.dict("sys.modules", {"pywebpush": mock_mod}):
                self.assertTrue(
                    send_web_push(
                        subscription={"endpoint": "https://push.example/x", "keys": {"p256dh": "a", "auth": "b"}},
                        title="t",
                        body="b",
                    )
                )
                mock_mod.webpush.side_effect = RuntimeError("boom")
                self.assertFalse(
                    send_web_push(
                        subscription={"endpoint": "https://push.example/y", "keys": {"p256dh": "a", "auth": "b"}},
                        title="t",
                        body="b",
                    )
                )


class HttpLaborGatewayHelperTests(SimpleTestCase):
    def setUp(self):
        self.gw = _HttpLaborGateway()
        self.gw.provider = "test"

    def test_parse_dt_and_get_json_errors(self):
        aware = timezone.now()
        self.assertEqual(self.gw._parse_dt(aware), aware)
        parsed = self.gw._parse_dt(datetime(2026, 1, 2, 15, 0, 0))
        self.assertTrue(timezone.is_aware(parsed))
        with self.assertRaises(LaborError):
            self.gw._parse_dt("not-a-date")

        with patch.object(
            self.gw, "_request_bytes", return_value=(200, json.dumps({"ok": True}).encode())
        ):
            self.assertEqual(self.gw._get_json("https://example.com/x"), {"ok": True})

        with patch.object(self.gw, "_request_bytes", return_value=(401, b"denied")):
            with self.assertRaises(LaborError) as ctx:
                self.gw._get_json("https://example.com/x")
            self.assertIn("401", str(ctx.exception))
        with patch.object(
            self.gw, "_request_bytes", side_effect=LaborError("test unreachable: down")
        ):
            with self.assertRaises(LaborError):
                self.gw._get_json("https://example.com/x")
        with patch.object(self.gw, "_request_bytes", return_value=(200, b"not-json")):
            with self.assertRaises(LaborError):
                self.gw._get_json("https://example.com/x")


@override_settings(LABOR_USE_FAKE=False)
class RealLaborGatewayTests(TestCase):
    def setUp(self):
        self.t = Tenant("GwMax")
        self.start = timezone.now()
        self.end = self.start + timedelta(hours=8)
        self.kw = dict(
            location=self.t.location,
            window_start=self.start,
            window_end=self.end,
        )

    def test_fake_gateway_demo_slots(self):
        slots = FakeLaborGateway().fetch_on_duty(
            secrets={}, config={"demo_names": ["A", "B"], "demo_roles": ["R"]}, **self.kw
        )
        self.assertEqual(len(slots), 2)

    def test_seven_shifts_requires_creds_and_parses(self):
        with self.assertRaises(LaborError):
            SevenShiftsGateway().fetch_on_duty(secrets={}, config={}, **self.kw)
        gw = SevenShiftsGateway()
        data = {
            "data": [
                {
                    "id": 9,
                    "start": self.start.isoformat(),
                    "end": self.end.isoformat(),
                    "user": {"first_name": "Ada", "last_name": "Lovelace", "email": "a@x.com"},
                    "role": {"name": "Bar"},
                }
            ]
        }
        with patch.object(gw, "_get_json", return_value=data):
            slots = gw.fetch_on_duty(
                secrets={"api_key": "k"}, config={"company_id": "c1", "location_id": "L1"}, **self.kw
            )
        self.assertEqual(slots[0].employee_name, "Ada Lovelace")

    def test_hotschedules_ignores_tenant_api_base(self):
        from django.conf import settings

        gw = HotSchedulesGateway()
        data = {
            "shifts": [
                {
                    "id": "hs1",
                    "employeeName": "Sam",
                    "jobName": "Host",
                    "startTime": self.start.isoformat(),
                    "endTime": self.end.isoformat(),
                }
            ]
        }
        with patch.object(gw, "_get_json", return_value=data) as get:
            slots = gw.fetch_on_duty(
                secrets={"api_key": "k"},
                config={"store_id": "42", "api_base": "https://evil.example/steal"},
                **self.kw,
            )
        self.assertEqual(slots[0].employee_name, "Sam")
        expected_base = settings.HOTSCHEDULES_API_BASE.rstrip("/")
        self.assertTrue(get.call_args[0][0].startswith(f"{expected_base}/schedule"))
        self.assertNotIn("evil.example", get.call_args[0][0])

    def test_sling_and_wheniwork(self):
        sling = SlingGateway()
        with patch.object(
            sling,
            "_get_json",
            return_value=[
                {
                    "id": 1,
                    "dtstart": self.start.isoformat(),
                    "dtend": self.end.isoformat(),
                    "user": {"name": "Jordan"},
                    "position": {"name": "Server"},
                }
            ],
        ):
            self.assertEqual(
                sling.fetch_on_duty(
                    secrets={"api_key": "k"}, config={"organization_id": "org"}, **self.kw
                )[0].employee_name,
                "Jordan",
            )
        wiw = WhenIWorkGateway()
        with patch.object(
            wiw,
            "_get_json",
            return_value={
                "shifts": [{"id": 3, "user_id": 7, "start_time": self.start.isoformat(), "end_time": self.end.isoformat(), "position_name": "Cook"}],
                "users": [{"id": 7, "first_name": "Kim", "last_name": "Lee"}],
            },
        ):
            self.assertEqual(
                wiw.fetch_on_duty(secrets={"api_key": "t"}, config={"location_id": "9"}, **self.kw)[0].employee_name,
                "Kim Lee",
            )

    def test_get_labor_gateway_unknown(self):
        with self.assertRaises(LaborError):
            get_labor_gateway("deputy")

    def test_list_labor_providers_fields(self):
        by_id = {p["id"]: p for p in list_labor_providers()}
        self.assertEqual(set(by_id), {"seven_shifts", "hotschedules", "sling", "wheniwork"})
        for pid, cfg in (
            ("seven_shifts", ["company_id"]),
            ("hotschedules", ["store_id"]),
            ("sling", ["organization_id"]),
            ("wheniwork", ["location_id"]),
        ):
            self.assertEqual(by_id[pid]["required_secrets"], ["api_key"])
            self.assertEqual(by_id[pid]["required_config"], cfg)
            self.assertIn("label", by_id[pid])


@override_settings(LABOR_USE_FAKE=True)
class MarketServiceTests(TestCase):
    def setUp(self):
        self.t = Tenant("MktFeat")
        self.owner = self.t.member("own@mktfeat.com", CapabilityTier.OWNER)
        self.owner.email = "own@mktfeat.com"
        self.owner.save(update_fields=["email"])

    def test_covers_snapshot_none_and_imports(self):
        self.assertIsNone(covers_snapshot_for(self.t.location))
        ImportRun.objects.create(
            organization=self.t.org,
            location=self.t.location,
            source=ImportSource.RESERVATIONS,
            status=RunState.SUCCEEDED,
            idempotency_key="cov-1",
            raw_snapshot={"rows": [{"covers": 4, "sales": "12.5"}, {"party_size": 2}]},
            rows_read=2,
            rows_applied=2,
            created_by=self.owner,
        )
        snap = covers_snapshot_for(self.t.location)
        self.assertEqual(snap["covers"], 6)
        ImportRun.objects.create(
            organization=self.t.org,
            location=self.t.location,
            source=ImportSource.POS_SALES,
            status=RunState.SUCCEEDED,
            idempotency_key="pos-1",
            raw_snapshot={"rows": [{"total": 50.0}]},
            rows_read=1,
            rows_applied=1,
            created_by=self.owner,
        )
        snap2 = covers_snapshot_for(self.t.location)
        self.assertEqual(snap2["source"], ImportSource.POS_SALES)

    def test_register_push_subscription(self):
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
            )
        self.assertEqual(sub.as_subscription_info()["endpoint"], "https://push.example/abc")
        self.assertIn("push", str(sub))
        with self.assertRaises(DomainError):
            register_push_subscription(
                user=self.owner,
                endpoint="https://evil.example/steal",
                p256dh="p256",
                auth="authk",
            )

    def test_upsert_unknown_and_sync_without_connection(self):
        with self.assertRaises(DomainError):
            upsert_integration(location=self.t.location, actor=self.owner, provider="homebase")
        with self.assertRaises(DomainError):
            sync_labor_roster(location=self.t.location, actor=self.owner, provider="seven_shifts")

    def test_weekly_emails_with_owner(self):
        with patch("shifts.services._send_email", return_value=True) as send:
            self.assertGreaterEqual(send_weekly_owner_emails(), 1)
            self.assertTrue(send.called)

    def test_weekly_emails_skips_org_without_owner_email(self):
        from shifts.models import Organization

        t = Tenant("NoMail")
        owner = t.member("noemail", CapabilityTier.OWNER)
        owner.email = ""
        owner.save(update_fields=["email"])
        Organization.objects.exclude(pk=t.org.pk).update(is_active=False)
        with patch("shifts.services._send_email", return_value=True) as send:
            self.assertEqual(send_weekly_owner_emails(), 0)
        send.assert_not_called()

    def test_weekly_task_and_roster_str(self):
        with patch("shifts.services.send_weekly_owner_emails", return_value=2):
            self.assertEqual(weekly_task.run(), {"sent": 2})
        sync_labor_roster(location=self.t.location, actor=self.owner, provider="fake")
        row = RosterAssignment.objects.filter(location=self.t.location).first()
        self.assertIn(row.employee_name, str(row))
        self.assertTrue(on_duty_for(self.t.location))


@override_settings(LABOR_USE_FAKE=True)
class MarketAPIAndViewTests(TestCase):
    def setUp(self):
        self.t = Tenant("MktView")
        self.owner = self.t.member("own@mktview.com", CapabilityTier.OWNER)
        self.manager = self.t.member("mgr@mktview.com", CapabilityTier.MANAGER)
        self.staff = self.t.member("staff@mktview.com", CapabilityTier.STAFF)
        self.token, self.secret = issue_api_token(
            location=self.t.location,
            owner=self.owner,
            name="mkt",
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

    def test_push_subscribe_201(self):
        resp = self.client.post(
            "/api/v1/notifications/push-subscribe/",
            data={
                "endpoint": "https://fcm.googleapis.com/fcm/send/xyz-max",
                "p256dh": "pk",
                "auth": "ak",
            },
            content_type="application/json",
            **self.auth,
        )
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertTrue(PushSubscription.objects.filter(endpoint__contains="xyz-max").exists())

    def test_integration_destroy_sync_bad_window_staff_forbidden(self):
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
        conn_id = create.json()["id"]
        sync = self.client.post(
            f"/api/v1/integrations/{conn_id}/sync/",
            data={"window_hours": 12},
            content_type="application/json",
            **self.auth,
        )
        self.assertEqual(sync.status_code, 200)
        bad = self.client.post(
            "/api/v1/labor/sync/",
            data={
                "location_id": self.t.location.id,
                "provider": "wheniwork",
                "window_hours": 0,
            },
            content_type="application/json",
            **self.auth,
        )
        self.assertEqual(bad.status_code, 400)
        self.client.force_login(self.staff)
        denied = self.client.post(
            f"/api/v1/integrations/{conn_id}/sync/",
            data={"window_hours": 12},
            content_type="application/json",
        )
        self.assertEqual(denied.status_code, 403)
        self.client.force_login(self.owner)
        delete = self.client.delete(f"/api/v1/integrations/{conn_id}/", **self.auth)
        self.assertEqual(delete.status_code, 204)
        self.assertFalse(IntegrationConnection.objects.filter(pk=conn_id).exists())

    def test_views_region_integrations_notifications_signup(self):
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(reverse("region_rollup")).status_code, 200)
        self.assertEqual(
            self.client.get(reverse("integrations_location", kwargs={"location_id": self.t.location.id})).status_code,
            200,
        )
        get = self.client.get(reverse("notification_settings"))
        self.assertEqual(get.status_code, 200)
        pref = notification_preference_for(self.owner)
        post = self.client.post(
            reverse("notification_settings"),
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

        self.client.logout()
        response = self.client.post(
            "/signup/",
            {
                "restaurant_name": "Night Bar",
                "email": "barpack@mktview.com",
                "password": "ferment-2026-xyz",
                "timezone_name": "America/Los_Angeles",
                "industry_pack": "bar",
            },
        )
        self.assertRedirects(response, "/", fetch_redirect_response=False)
        self.assertTrue(
            TemplateItem.objects.filter(title="Ice wells filled", organization__name__startswith="Night Bar").exists()
        )

    def test_disconnect_clears_connection(self):
        conn = upsert_integration(
            location=self.t.location,
            actor=self.manager,
            provider="sling",
            config={"organization_id": "o1"},
            secrets={"api_key": "k"},
        )
        self.client.force_login(self.manager)
        resp = self.client.post(
            reverse(
                "integrations_disconnect",
                kwargs={"location_id": self.t.location.id, "connection_id": conn.id},
            )
        )
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(IntegrationConnection.objects.filter(pk=conn.id).exists())

    def test_forms_and_deliver_email(self):
        self.assertTrue(
            LaborIntegrationForm(
                data={"provider": "seven_shifts", "api_key": "secret-key", "company_id": "c1"}
            ).is_valid()
        )
        pref = notification_preference_for(self.owner)
        nform = NotificationPreferenceForm(
            data={
                "daily_digest": True,
                "email_immediate": False,
                "sms_immediate": True,
                "push_immediate": True,
                "phone_number": "+15551112222",
            },
            instance=pref,
        )
        self.assertTrue(nform.is_valid(), nform.errors)
        self.assertTrue(
            SignupForm(
                data={
                    "restaurant_name": "Cafe",
                    "email": "cafe-new@mkt.com",
                    "password": "ferment-2026-xyz",
                    "timezone_name": "America/Los_Angeles",
                    "industry_pack": "bar",
                }
            ).is_valid()
        )
        _, _, loc = signup_restaurant(
            email="svc-bar@x.com",
            password="ferment-2026-xyz",
            restaurant_name="Svc Bar",
            timezone_name="America/Los_Angeles",
            industry_pack="bar",
        )
        self.assertTrue(loc.pk)
        with patch("shifts.tasks.EmailMessage") as EM:
            msg = MagicMock()
            EM.return_value = msg
            self.assertEqual(deliver_email.run("subj", "body", ["a@b.com"]), {"sent": ["a@b.com"]})