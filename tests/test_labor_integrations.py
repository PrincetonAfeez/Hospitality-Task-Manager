"""Labor adapters (7shifts / HotSchedules / Sling / When I Work) + API."""
from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from shifts.enums import ApiScope, CapabilityTier, IntegrationStatus
from shifts.labor import (
    FakeLaborGateway,
    HotSchedulesGateway,
    LaborError,
    SevenShiftsGateway,
    SlingGateway,
    WhenIWorkGateway,
    get_labor_gateway,
    list_labor_providers,
)
from shifts.models import IntegrationConnection, RosterAssignment
from shifts.services import (
    issue_api_token,
    on_duty_for,
    send_weekly_owner_emails,
    sync_labor_roster,
    upsert_integration,
)
from tests.factories import Tenant


class LaborGatewayUnitTests(TestCase):
    def test_provider_catalog(self):
        providers = {p["id"] for p in list_labor_providers()}
        self.assertEqual(
            providers, {"seven_shifts", "hotschedules", "sling", "wheniwork"}
        )

    @override_settings(LABOR_USE_FAKE=True)
    def test_fake_gateway_forced(self):
        self.assertIsInstance(get_labor_gateway("seven_shifts"), FakeLaborGateway)

    @override_settings(LABOR_USE_FAKE=False)
    def test_real_gateways_selected(self):
        self.assertIsInstance(get_labor_gateway("seven_shifts"), SevenShiftsGateway)
        self.assertIsInstance(get_labor_gateway("hotschedules"), HotSchedulesGateway)
        self.assertIsInstance(get_labor_gateway("sling"), SlingGateway)
        self.assertIsInstance(get_labor_gateway("wheniwork"), WhenIWorkGateway)

    @override_settings(LABOR_USE_FAKE=False)
    def test_seven_shifts_requires_credentials(self):
        t = Tenant("7s")
        with self.assertRaises(LaborError):
            SevenShiftsGateway().fetch_on_duty(
                location=t.location,
                secrets={},
                config={},
                window_start=timezone.now(),
                window_end=timezone.now() + timedelta(hours=8),
            )


@override_settings(LABOR_USE_FAKE=True)
class LaborSyncServiceTests(TestCase):
    def setUp(self):
        self.t = Tenant("Labor Co")
        self.owner = self.t.member("owner@labor.com", CapabilityTier.OWNER)

    def test_sync_fake_creates_roster(self):
        result = sync_labor_roster(
            location=self.t.location, actor=self.owner, provider="fake"
        )
        self.assertGreater(result["count"], 0)
        self.assertEqual(
            RosterAssignment.objects.filter(location=self.t.location).count(),
            result["count"],
        )
        on_duty = on_duty_for(self.t.location)
        self.assertTrue(on_duty)

    def test_upsert_and_sync_named_provider(self):
        conn = upsert_integration(
            location=self.t.location,
            actor=self.owner,
            provider="seven_shifts",
            config={"company_id": "c1"},
            secrets={"api_key": "test-key"},
        )
        self.assertEqual(conn.status, IntegrationStatus.CONNECTED)
        result = sync_labor_roster(
            location=self.t.location, actor=self.owner, provider="seven_shifts"
        )
        self.assertGreaterEqual(result["count"], 1)
        conn.refresh_from_db()
        self.assertEqual(conn.status, IntegrationStatus.CONNECTED)
        self.assertIsNotNone(conn.last_synced_at)


@override_settings(LABOR_USE_FAKE=True)
class LaborAPITests(TestCase):
    def setUp(self):
        self.t = Tenant("API Labor")
        self.owner = self.t.member("api-owner@labor.com", CapabilityTier.OWNER)
        self.token, self.secret = issue_api_token(
            location=self.t.location,
            owner=self.owner,
            name="labor",
            scopes=[
                ApiScope.READ_LABOR,
                ApiScope.WRITE_LABOR,
                ApiScope.READ_INTEGRATIONS,
                ApiScope.WRITE_INTEGRATIONS,
            ],
            actor=self.owner,
        )
        self.auth = {"HTTP_AUTHORIZATION": f"Bearer {self.secret}"}

    def test_list_providers(self):
        response = self.client.get("/api/v1/labor/", **self.auth)
        self.assertEqual(response.status_code, 200)
        ids = {p["id"] for p in response.json()["providers"]}
        self.assertIn("seven_shifts", ids)
        self.assertIn("wheniwork", ids)

    def test_connect_and_sync_via_api(self):
        create = self.client.post(
            "/api/v1/integrations/",
            data={
                "location_id": self.t.location.id,
                "provider": "sling",
                "config": {"organization_id": "org-1"},
                "secrets": {"api_key": "sling-key"},
            },
            content_type="application/json",
            **self.auth,
        )
        self.assertEqual(create.status_code, 201, create.content)
        sync = self.client.post(
            "/api/v1/labor/sync/",
            data={
                "location_id": self.t.location.id,
                "provider": "sling",
            },
            content_type="application/json",
            **self.auth,
        )
        self.assertEqual(sync.status_code, 200, sync.content)
        on_duty = self.client.get(
            f"/api/v1/labor/on-duty/?location={self.t.location.id}", **self.auth
        )
        self.assertEqual(on_duty.status_code, 200)
        self.assertGreater(on_duty.json()["count"], 0)

    def test_scope_gate(self):
        _, weak = issue_api_token(
            location=self.t.location,
            owner=self.owner,
            name="tasks-only",
            scopes=[ApiScope.READ_TASKS],
            actor=self.owner,
        )
        response = self.client.get(
            "/api/v1/labor/", HTTP_AUTHORIZATION=f"Bearer {weak}"
        )
        self.assertEqual(response.status_code, 403)


class WeeklyOwnerEmailTests(TestCase):
    def test_sends_when_owner_exists(self):
        t = Tenant("Weekly")
        owner = t.member("owner@weekly.com", CapabilityTier.OWNER)
        owner.email = "owner@weekly.com"
        owner.save(update_fields=["email"])
        with patch("shifts.services._send_email", return_value=True) as send:
            sent = send_weekly_owner_emails()
        self.assertEqual(sent, 1)
        self.assertTrue(send.called)


class IntegrationsUITests(TestCase):
    def setUp(self):
        self.t = Tenant("UI Labor")
        self.owner = self.t.member("ui@labor.com", CapabilityTier.OWNER)

    @override_settings(LABOR_USE_FAKE=True)
    def test_integrations_page_and_connect(self):
        self.client.force_login(self.owner)
        page = self.client.get(f"/locations/{self.t.location.id}/integrations/")
        self.assertEqual(page.status_code, 200)
        post = self.client.post(
            f"/locations/{self.t.location.id}/integrations/",
            {
                "provider": "wheniwork",
                "api_key": "wiw-key",
                "company_id": "loc-9",
            },
        )
        self.assertEqual(post.status_code, 302)
        self.assertTrue(
            IntegrationConnection.objects.filter(
                location=self.t.location, provider="wheniwork"
            ).exists()
        )
        self.assertTrue(
            RosterAssignment.objects.filter(location=self.t.location).exists()
        )

    def test_region_rollup_page(self):
        self.client.force_login(self.owner)
        response = self.client.get("/regions/")
        self.assertEqual(response.status_code, 200)
