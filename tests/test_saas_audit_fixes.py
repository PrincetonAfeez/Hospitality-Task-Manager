"""Regression tests for SaaS framework audit Critical/High remediations."""
from __future__ import annotations

from unittest.mock import patch

from django.test import TestCase, override_settings
from django.urls import reverse

from shifts.enums import CapabilityTier
from shifts.models import (
    DomainError,
    IntegrationConnection,
    NotificationPreference,
    RosterAssignment,
)
from shifts.notify_channels import validate_push_endpoint
from shifts.services import (
    disconnect_integration,
    export_tenant,
    register_push_subscription,
    sync_labor_roster,
    upsert_integration,
)
from tests.factories import Tenant


def _public_addrinfo(ip="93.184.216.34", port=443):
    return [(None, None, None, None, (ip, port))]


@override_settings(LABOR_USE_FAKE=True)
class UpsertWebhookValidationTests(TestCase):
    def setUp(self):
        self.t = Tenant("UpsertClean")
        self.owner = self.t.member("own@upsertclean.com", CapabilityTier.OWNER)

    def test_webhook_upsert_rejects_private_url(self):
        with patch("shifts.webhooks._resolve", return_value=_public_addrinfo("127.0.0.1")):
            with self.assertRaises(DomainError):
                upsert_integration(
                    location=self.t.location,
                    actor=self.owner,
                    provider="webhook",
                    config={"url": "https://loopback.example/hook"},
                    secrets={"signing_secret": "s"},
                )

    def test_webhook_upsert_accepts_public_url(self):
        with patch("shifts.webhooks._resolve", return_value=_public_addrinfo()):
            conn = upsert_integration(
                location=self.t.location,
                actor=self.owner,
                provider="webhook",
                config={"url": "https://hooks.example.com/hook"},
                secrets={"signing_secret": "s"},
            )
        self.assertEqual(conn.provider, "webhook")
        self.assertEqual(conn.config["url"], "https://hooks.example.com/hook")

    def test_hotschedules_upsert_strips_api_base(self):
        conn = upsert_integration(
            location=self.t.location,
            actor=self.owner,
            provider="hotschedules",
            config={"store_id": "42", "api_base": "https://evil.example/api"},
            secrets={"api_key": "k"},
        )
        self.assertNotIn("api_base", conn.config)
        self.assertEqual(conn.config.get("store_id"), "42")


@override_settings(LABOR_USE_FAKE=True)
class PushEndpointAllowlistTests(TestCase):
    def setUp(self):
        self.t = Tenant("PushAllow")
        self.owner = self.t.member("own@pushallow.com", CapabilityTier.OWNER)

    def test_rejects_non_allowlisted_host(self):
        with self.assertRaises(DomainError):
            validate_push_endpoint("https://evil.example/push")
        with self.assertRaises(DomainError):
            register_push_subscription(
                user=self.owner,
                endpoint="http://fcm.googleapis.com/x",
                p256dh="a",
                auth="b",
            )

    def test_accepts_fcm_host(self):
        endpoint = "https://fcm.googleapis.com/fcm/send/abc"
        self.assertEqual(validate_push_endpoint(endpoint), endpoint)
        sub = register_push_subscription(
            user=self.owner, endpoint=endpoint, p256dh="pk", auth="ak"
        )
        self.assertEqual(sub.endpoint, endpoint)


@override_settings(LABOR_USE_FAKE=True)
class ExportCompletenessTests(TestCase):
    def setUp(self):
        self.t = Tenant("ExportGDPR")
        self.owner = self.t.member("own@exportgdpr.com", CapabilityTier.OWNER)

    def test_export_includes_roster_prefs_and_push(self):
        sync_labor_roster(location=self.t.location, actor=self.owner, provider="fake")
        NotificationPreference.objects.update_or_create(
            user=self.owner,
            defaults={
                "sms_immediate": True,
                "push_immediate": True,
                "phone_number": "+15551212",
            },
        )
        register_push_subscription(
            user=self.owner,
            endpoint="https://fcm.googleapis.com/fcm/send/export-test",
            p256dh="pk",
            auth="ak",
        )
        data = export_tenant(self.t.org)
        self.assertTrue(data["roster_assignments"])
        self.assertTrue(
            any(r.get("employee_name") for r in data["roster_assignments"])
        )
        prefs = data["notification_preferences"]
        self.assertTrue(any(p.get("sms_immediate") for p in prefs))
        self.assertTrue(
            any("fcm.googleapis.com" in p["endpoint"] for p in data["push_subscriptions"])
        )


@override_settings(LABOR_USE_FAKE=True)
class DisconnectClearsRosterTests(TestCase):
    def setUp(self):
        self.t = Tenant("DiscRoster")
        self.owner = self.t.member("own@discroster.com", CapabilityTier.OWNER)

    def test_disconnect_deletes_roster_rows(self):
        sync_labor_roster(location=self.t.location, actor=self.owner, provider="fake")
        self.assertTrue(RosterAssignment.objects.filter(location=self.t.location).exists())
        conn = IntegrationConnection.objects.get(location=self.t.location, provider="fake")
        disconnect_integration(location=self.t.location, actor=self.owner, connection=conn)
        self.assertFalse(
            RosterAssignment.objects.filter(location=self.t.location, provider="fake").exists()
        )
        self.assertFalse(
            IntegrationConnection.objects.filter(location=self.t.location, provider="fake").exists()
        )

    def test_disconnect_view_clears_roster(self):
        sync_labor_roster(location=self.t.location, actor=self.owner, provider="fake")
        conn = IntegrationConnection.objects.get(location=self.t.location, provider="fake")
        self.client.force_login(self.owner)
        resp = self.client.post(
            reverse(
                "integrations_disconnect",
                kwargs={"location_id": self.t.location.id, "connection_id": conn.id},
            )
        )
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(RosterAssignment.objects.filter(location=self.t.location).exists())


class RegionRollupScoreThenCapTests(TestCase):
    def test_rollup_scores_before_cap(self):
        from shifts.analytics import ROLLUP_RESULT_LIMIT, Window, rollup
        from shifts.models import Location, Membership

        t = Tenant("RollCap")
        owner = t.member("own@rollcap.com", CapabilityTier.OWNER)
        loc_b = Location.objects.create(
            organization=t.org, name="ZZZ Worst Name First", timezone="UTC", is_active=True
        )
        Membership.objects.create(
            organization=t.org,
            location=loc_b,
            user=owner,
            capability_tier=CapabilityTier.OWNER,
            is_active=True,
        )
        cards = rollup([t.location, loc_b], window=Window.trailing(days=7))
        self.assertEqual(len(cards), 2)
        self.client.force_login(owner)
        resp = self.client.get(reverse("region_rollup"))
        self.assertEqual(resp.status_code, 200)
        self.assertIn("rollup_cap", resp.context)
        self.assertEqual(resp.context["rollup_cap"], ROLLUP_RESULT_LIMIT)

    def test_analytics_api_applies_same_cap(self):
        from shifts.analytics import ROLLUP_RESULT_LIMIT, rollup
        from shifts.enums import ApiScope
        from shifts.services import issue_api_token

        t = Tenant("ApiCap")
        owner = t.member("own@apicap.com", CapabilityTier.OWNER)
        _, secret = issue_api_token(
            location=t.location,
            owner=owner,
            name="analytics",
            scopes=[ApiScope.READ_ANALYTICS],
            actor=owner,
        )
        resp = self.client.get("/api/v1/analytics/", HTTP_AUTHORIZATION=f"Bearer {secret}")
        self.assertEqual(resp.status_code, 200)
        self.assertLessEqual(resp.json()["count"], ROLLUP_RESULT_LIMIT)
        # Direct rollup helper also truncates
        self.assertLessEqual(len(rollup([t.location] * 3)), ROLLUP_RESULT_LIMIT)


class ExportRegionMemberTests(TestCase):
    def test_export_includes_region_only_member_prefs(self):
        from shifts.models import NotificationPreference, Region, RegionMembership
        from shifts.services import export_tenant
        from tests.factories import make_user

        t = Tenant("RegExport")
        t.member("own@regexport.com", CapabilityTier.OWNER)
        region = Region.objects.create(organization=t.org, name="West")
        area = make_user("area@regexport.com")
        RegionMembership.objects.create(
            region=region,
            user=area,
            capability_tier=CapabilityTier.MANAGER,
            is_active=True,
        )
        NotificationPreference.objects.create(
            user=area, sms_immediate=True, phone_number="+15550001111"
        )
        data = export_tenant(t.org)
        self.assertTrue(
            any(p.get("user__username") == "area@regexport.com" for p in data["notification_preferences"])
        )


class TermsPageTests(TestCase):
    def test_terms_are_not_placeholder(self):
        resp = self.client.get(reverse("terms"))
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()
        self.assertNotIn("Placeholder terms", body)
        self.assertIn("/settings/export/", body)
        self.assertIn("Settings → Export", body)
