"""Coverage for tasks, reports, client_ip, schema, signals, management, billing."""
from __future__ import annotations

import json
import os
import tempfile
from io import StringIO
from unittest.mock import MagicMock, patch

from django.core.management import call_command
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from shifts.analytics import Window
from shifts.billing import BillingError, FakeGateway, sign_fake_webhook
from shifts.client_ip import client_ip
from shifts.crypto import SecretDecryptionError, open_secrets, seal_secrets
from shifts.enums import (
    CapabilityTier,
    EvidenceKind,
    ExportKind,
    RunState,
    SubscriptionStatus,
    TaskState,
)
from shifts.evidence import validate_evidence
from shifts.forms import LaborIntegrationForm
from shifts.policies import InsufficientTier, NotAMember, require_tier
from shifts.reports import build_compliance_pdf
from shifts.schema import ApiTokenAuthenticationScheme
from shifts.selectors import current_shift_for, task_counts_for, visible_tasks_for
from shifts.services import materialize_shift_tasks, sync_subscription_seats
from shifts.tasks import (
    build_export,
    deliver_email,
    reconcile_pending_jobs,
    run_template_rollout,
    send_weekly_owner_emails,
)
from shifts.models import ExportRun, Membership, Subscription, TaskInstance
from tests.factories import Tenant, make_user, photo_upload


class ClientIpEdgeTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    @override_settings(NUM_PROXIES=0)
    def test_no_xff_uses_remote(self):
        req = self.factory.get("/")
        req.META["REMOTE_ADDR"] = "8.8.8.8"
        self.assertEqual(client_ip(req), "8.8.8.8")

    @override_settings(NUM_PROXIES=1)
    def test_short_xff_chain_falls_back(self):
        req = self.factory.get("/", HTTP_X_FORWARDED_FOR="9.9.9.9")
        req.META["REMOTE_ADDR"] = "1.2.3.4"
        self.assertEqual(client_ip(req), "1.2.3.4")

    @override_settings(NUM_PROXIES=1)
    def test_one_proxy_picks_client(self):
        req = self.factory.get("/", HTTP_X_FORWARDED_FOR="client, proxy")
        req.META["REMOTE_ADDR"] = "proxy"
        self.assertEqual(client_ip(req), "client")


class SchemaExtensionTests(SimpleTestCase):
    def test_api_token_auth_extension(self):
        ext = ApiTokenAuthenticationScheme(None)
        self.assertEqual(ext.name, "bearerAuth")
        scheme = ext.get_security_definition(auto_schema=None)
        self.assertEqual(scheme["scheme"], "bearer")


class CompliancePdfTests(TestCase):
    def test_build_compliance_pdf_bytes(self):
        t = Tenant("PdfMax")
        pdf = build_compliance_pdf(t.location, window=Window.trailing(days=7))
        self.assertTrue(pdf.startswith(b"%PDF"))
        t.item("Count safe")
        materialize_shift_tasks(t.shift)
        TaskInstance.objects.filter(shift=t.shift).update(state=TaskState.COMPLETED)
        pdf2 = build_compliance_pdf(t.location)
        self.assertGreater(len(pdf2), len(pdf))


class CeleryModuleTests(TestCase):
    def test_reconcile_pending_jobs(self):
        result = reconcile_pending_jobs.run(stale_seconds=1)
        self.assertIn("exports", result)

    def test_build_export_missing(self):
        self.assertEqual(build_export.run(999999), {"missing": 999999})

    def test_run_template_rollout_missing(self):
        self.assertEqual(run_template_rollout.run(999999), {"missing": 999999})

    def test_send_weekly_owner_emails_task(self):
        with patch("shifts.services.send_weekly_owner_emails", return_value=0):
            self.assertEqual(send_weekly_owner_emails.run(), {"sent": 0})

    def test_deliver_email_success(self):
        with patch("shifts.tasks.EmailMessage") as EM:
            msg = MagicMock()
            EM.return_value = msg
            self.assertEqual(deliver_email.run("s", "b", ["x@y.com"]), {"sent": ["x@y.com"]})


class CryptoAndEvidenceTests(TestCase):
    def test_crypto_seal_open_and_bad_key(self):
        from cryptography.fernet import Fernet

        key1 = Fernet.generate_key().decode()
        key2 = Fernet.generate_key().decode()
        with override_settings(FIELD_ENCRYPTION_KEY=key1):
            sealed = seal_secrets({"api_key": "abc"})
            self.assertEqual(open_secrets(sealed)["api_key"], "abc")
        self.assertEqual(open_secrets({"plain": "legacy"}), {"plain": "legacy"})
        with override_settings(FIELD_ENCRYPTION_KEY=key2):
            with self.assertRaises(SecretDecryptionError):
                open_secrets(sealed)

    def test_evidence_image_and_signoff_edges(self):
        from django.core.files.uploadedfile import SimpleUploadedFile

        huge = SimpleUploadedFile("big.jpg", b"\xff\xd8\xff" + b"\x00" * 20, content_type="image/jpeg")
        with override_settings(EVIDENCE_MAX_BYTES=10):
            self.assertFalse(validate_evidence(kind=EvidenceKind.PHOTO, file=huge).ok)
        self.assertFalse(validate_evidence(kind=EvidenceKind.SIGN_OFF, text_value="  ").ok)
        self.assertTrue(validate_evidence(kind=EvidenceKind.PHOTO, file=photo_upload()).ok)


class FakeGatewayTests(SimpleTestCase):
    def test_charge_and_webhook(self):
        gw = FakeGateway()
        ok = gw.charge(customer_id="cus_x", amount_cents=100, card_last4="4242")
        self.assertTrue(ok.succeeded)
        bad = gw.charge(customer_id="cus_x", amount_cents=100, card_last4="0002")
        self.assertFalse(bad.succeeded)
        body = json.dumps({"id": "evt_1", "type": "x", "organization_id": 1}).encode()
        sig = sign_fake_webhook(body)
        event = gw.parse_webhook(body=body, signature=sig)
        self.assertEqual(event.event_id, "evt_1")
        with self.assertRaises(BillingError):
            gw.parse_webhook(body=body, signature="bad")


class PolicyAndSelectorTests(TestCase):
    def setUp(self):
        self.t = Tenant("ModMax")
        self.manager = self.t.member("mgr@mod.com", CapabilityTier.MANAGER)
        self.staff = self.t.member("staff@mod.com", CapabilityTier.STAFF, stations=[self.t.bar])
        self.t.item("Bar only", stations=[self.t.bar])
        materialize_shift_tasks(self.t.shift)

    def test_policy_insufficient_tier(self):
        with self.assertRaises(InsufficientTier):
            require_tier(self.staff, self.t.location, CapabilityTier.MANAGER)
        stranger = make_user("stranger@mod.com")
        with self.assertRaises(NotAMember):
            require_tier(stranger, self.t.location, CapabilityTier.STAFF)

    def test_selectors_current_and_counts(self):
        self.assertEqual(current_shift_for(self.t.location).pk, self.t.shift.pk)
        tasks = visible_tasks_for(self.staff, self.t.shift)
        counts = task_counts_for(tasks)
        self.assertEqual(counts["total"], 1)


class FormLaborTests(SimpleTestCase):
    def test_labor_integration_form_requires_key(self):
        form = LaborIntegrationForm(data={"provider": "hotschedules", "api_key": "", "company_id": "1"})
        self.assertFalse(form.is_valid())
        form = LaborIntegrationForm(
            data={"provider": "wheniwork", "api_key": "tok", "company_id": "loc9"}
        )
        self.assertTrue(form.is_valid())


class SignalSeatSyncTests(TestCase):
    def test_membership_save_calls_sync_on_stripe(self):
        t = Tenant("SigMax")
        Subscription.objects.create(
            organization=t.org,
            plan="pro",
            status=SubscriptionStatus.ACTIVE,
            gateway_subscription_id="sub_sig_max",
        )
        gateway = MagicMock()
        with override_settings(BILLING_GATEWAY="stripe"):
            with patch("shifts.services.get_gateway", return_value=gateway):
                user = make_user("seat@sig.com")
                Membership.objects.create(
                    organization=t.org,
                    user=user,
                    location=t.location,
                    capability_tier=CapabilityTier.STAFF,
                )
                gateway.update_subscription_quantity.assert_called()


class BackupCommandMockTests(TestCase):
    def test_backup_command_dry_run_mocked(self):
        t = Tenant("BkMax")
        t.member("bk@x.com", CapabilityTier.OWNER)
        with tempfile.TemporaryDirectory() as tmp:
            with patch("shifts.management.commands.backup.call_command") as dump:
                out = StringIO()
                call_command("backup", f"--output-dir={tmp}", stdout=out)
                dump.assert_called()
                self.assertIn("Backup", out.getvalue())


class ExportRunTaskAlreadyHandledTests(TestCase):
    def test_build_export_skips_running(self):
        t = Tenant("ExpRun")
        mgr = t.member("mgr@ex.com", CapabilityTier.MANAGER)
        run = ExportRun.objects.create(
            organization=t.org,
            location=t.location,
            kind=ExportKind.SHIFT_SUMMARY,
            params={},
            status=RunState.RUNNING,
            created_by=mgr,
        )
        self.assertEqual(build_export.run(run.pk), {"already_handled": run.pk, "status": RunState.RUNNING})


class BillingSyncSeatsTests(TestCase):
    def test_sync_seats_noop_fake_gateway(self):
        t = Tenant("SeatFake")
        sub = Subscription.objects.create(
            organization=t.org,
            plan="pro",
            status=SubscriptionStatus.ACTIVE,
            gateway_subscription_id="sub_fake",
        )
        with override_settings(BILLING_GATEWAY="fake"):
            sync_subscription_seats(sub, enqueue_retry=False)