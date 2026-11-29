"""Operability baseline — module 11 (health, backup, GDPR export/delete)."""
from __future__ import annotations

import gzip
import json
import os
import tempfile
from io import StringIO

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase

from shifts.enums import AuditVerb, CapabilityTier
from shifts.models import AuditEvent, BillingEvent, DomainError, Membership, Organization
from shifts.services import delete_tenant, export_tenant, signup_restaurant
from tests.factories import Tenant


class HealthEndpointTests(TestCase):
    def test_healthz_is_public_and_cheap(self):
        response = self.client.get("/healthz")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"ok")

    def test_readyz_reports_database_ok(self):
        response = self.client.get("/readyz")
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["checks"]["database"], "ok")


class TenantExportTests(TestCase):
    def test_export_contains_the_org_and_excludes_other_tenants(self):
        owner, org, location = signup_restaurant(
            email="owner@x.com", password="ferment-2026-xyz",
            restaurant_name="Exported", timezone_name="America/Los_Angeles",
        )
        other = Tenant("Other")
        other.member("someone@x.com", CapabilityTier.STAFF)

        data = export_tenant(org)

        self.assertEqual(data["organization"]["name"], "Exported")
        self.assertEqual(len(data["locations"]), 1)
        emails = {row["user__email"] for row in data["team"]}
        self.assertIn("owner@x.com", emails)
        self.assertNotIn("someone@x.com", emails)  # other tenant is not leaked

    def test_export_signals_audit_truncation(self):
        _, org, _ = signup_restaurant(
            email="a@x.com", password="ferment-2026-xyz",
            restaurant_name="Small", timezone_name="America/Los_Angeles",
        )
        data = export_tenant(org)
        self.assertIn("audit_events_total", data)
        self.assertFalse(data["audit_events_truncated"])  # a fresh org is well under the cap

    def test_owner_can_download_their_data(self):
        signup_restaurant(
            email="owner@x.com", password="ferment-2026-xyz",
            restaurant_name="Download", timezone_name="America/Los_Angeles",
        )
        self.assertTrue(self.client.login(username="owner@x.com", password="ferment-2026-xyz"))
        response = self.client.get("/settings/export/")
        self.assertEqual(response.status_code, 200)
        self.assertIn("attachment", response["Content-Disposition"])
        self.assertEqual(json.loads(response.content)["organization"]["name"], "Download")

    def test_a_non_owner_cannot_export(self):
        _, org, location = signup_restaurant(
            email="owner@x.com", password="ferment-2026-xyz",
            restaurant_name="Guarded", timezone_name="America/Los_Angeles",
        )
        staff = get_user_model().objects.create_user("staff@x.com", password="floor-pass-9871")
        Membership.objects.create(
            organization=org, user=staff, location=location, capability_tier=CapabilityTier.STAFF
        )
        self.assertTrue(self.client.login(username="staff@x.com", password="floor-pass-9871"))
        self.assertEqual(self.client.get("/settings/export/").status_code, 404)


class TenantDeleteTests(TestCase):
    def test_delete_removes_the_tenant_and_its_audit_trail_but_spares_others(self):
        doomed = Tenant("Doomed")
        doomed.member("gone@x.com", CapabilityTier.OWNER)
        # Audit events PROTECT the org + location; deletion must clear them first.
        AuditEvent.objects.create(
            organization=doomed.org, location=doomed.location,
            verb=AuditVerb.SIGNUP_COMPLETED, target_type="Organization",
            target_id=str(doomed.org.id),
        )
        # BillingEvent.organization is SET_NULL: without an explicit purge these
        # would survive erasure as null-org residue.
        BillingEvent.objects.create(
            organization=doomed.org, gateway_event_id="evt_doomed",
            event_type="x", processed=True,
        )
        survivor = Tenant("Survivor")
        survivor.member("keep@x.com", CapabilityTier.OWNER)

        manifest = delete_tenant(doomed.org, reason="Owner requested erasure")

        self.assertFalse(Organization.objects.filter(pk=doomed.org.id).exists())
        self.assertTrue(Organization.objects.filter(pk=survivor.org.id).exists())
        self.assertFalse(AuditEvent.objects.filter(location=doomed.location).exists())
        self.assertFalse(BillingEvent.objects.filter(gateway_event_id="evt_doomed").exists())
        # The owner's only tie was this tenant -> removed; the survivor's owner stays.
        self.assertFalse(get_user_model().objects.filter(username="gone@x.com").exists())
        self.assertTrue(get_user_model().objects.filter(username="keep@x.com").exists())
        self.assertEqual(manifest["users_deleted"], 1)

    def test_delete_requires_a_reason(self):
        t = Tenant("NoReason")
        with self.assertRaises(DomainError):
            delete_tenant(t.org, reason="")

    def test_keep_users_flag_spares_the_account(self):
        t = Tenant("KeepUser")
        t.member("stays@x.com", CapabilityTier.OWNER)
        delete_tenant(t.org, reason="test", purge_orphan_users=False)
        self.assertTrue(get_user_model().objects.filter(username="stays@x.com").exists())


class ManagementCommandTests(TestCase):
    def test_backup_writes_a_gzipped_json_snapshot(self):
        Tenant("Backed Up")
        with tempfile.TemporaryDirectory() as tmp:
            call_command("backup", "--output-dir", tmp)
            files = [f for f in os.listdir(tmp) if f.endswith(".json.gz")]
            self.assertEqual(len(files), 1)
            with gzip.open(os.path.join(tmp, files[0]), "rt", encoding="utf-8") as handle:
                self.assertIsInstance(json.load(handle), list)  # valid dumpdata JSON

    def test_a_backup_can_be_restored_after_data_loss(self):
        # The whole point of a backup: prove the documented restore actually works.
        t = Tenant("Restorable")
        org_id = t.org.id
        with tempfile.TemporaryDirectory() as tmp:
            call_command("backup", "--output-dir", tmp)
            backup_path = os.path.join(
                tmp, next(f for f in os.listdir(tmp) if f.endswith(".json.gz"))
            )
            # Simulate catastrophic loss of this tenant, then restore from the snapshot.
            t.org.delete()
            self.assertFalse(Organization.objects.filter(pk=org_id).exists())
            call_command("loaddata", backup_path, verbosity=0)
        self.assertTrue(Organization.objects.filter(pk=org_id).exists())

    def test_export_tenant_command_emits_json(self):
        _, org, _ = signup_restaurant(
            email="owner@x.com", password="ferment-2026-xyz",
            restaurant_name="CmdExport", timezone_name="America/Los_Angeles",
        )
        out = StringIO()
        call_command("export_tenant", str(org.id), stdout=out)
        self.assertEqual(json.loads(out.getvalue())["organization"]["name"], "CmdExport")

    def test_delete_tenant_command_erases_with_yes(self):
        t = Tenant("CmdDelete")
        t.member("cmd@x.com", CapabilityTier.OWNER)
        call_command("delete_tenant", str(t.org.id), "--reason", "cli", "--yes", stdout=StringIO())
        self.assertFalse(Organization.objects.filter(pk=t.org.id).exists())
