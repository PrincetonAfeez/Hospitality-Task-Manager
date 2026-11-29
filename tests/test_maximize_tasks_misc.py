"""Maximize coverage: celery task edges, backup command, schema, signals extras."""
from __future__ import annotations

from io import StringIO
from unittest.mock import MagicMock, patch

from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings

from shifts.enums import CapabilityTier, SubscriptionStatus
from shifts.models import Subscription
from shifts.schema import ApiTokenAuthenticationScheme
from shifts.tasks import (
    deliver_email,
    reconcile_pending_jobs,
    send_weekly_owner_emails,
)
from tests.factories import Tenant


class CeleryExtraTaskTests(TestCase):
    def test_reconcile_pending_jobs_runs(self):
        result = reconcile_pending_jobs.run(stale_seconds=1)
        self.assertIsInstance(result, dict)
        self.assertIn("exports", result)

    def test_deliver_email_retries_on_failure(self):
        with patch("shifts.tasks.EmailMessage") as EM:
            msg = MagicMock()
            msg.send.side_effect = RuntimeError("smtp down")
            EM.return_value = msg
            with patch.object(deliver_email, "retry", side_effect=RuntimeError("retry")):
                with self.assertRaises(RuntimeError):
                    deliver_email.run("s", "b", ["x@y.com"])

    def test_weekly_owner_email_task(self):
        with patch("shifts.services.send_weekly_owner_emails", return_value=0):
            self.assertEqual(send_weekly_owner_emails.run(), {"sent": 0})


class SchemaExtensionTests(SimpleTestCase):
    def test_bearer_scheme_target_class(self):
        target = ApiTokenAuthenticationScheme.target_class
        target_s = target if isinstance(target, str) else getattr(target, "__name__", str(target))
        self.assertIn("ApiTokenAuthentication", target_s)
        self.assertEqual(ApiTokenAuthenticationScheme.name, "bearerAuth")
        scheme = object.__new__(ApiTokenAuthenticationScheme)
        definition = ApiTokenAuthenticationScheme.get_security_definition(scheme, None)
        self.assertEqual(definition["scheme"], "bearer")
        self.assertEqual(definition["type"], "http")


class BackupCommandTests(TestCase):
    def test_backup_writes_archive(self):
        import os
        import tempfile

        t = Tenant("BackupCo")
        t.member("b@x.com", CapabilityTier.OWNER)
        with tempfile.TemporaryDirectory() as tmp:
            out = StringIO()
            call_command("backup", f"--output-dir={tmp}", stdout=out)
            files = os.listdir(tmp)
            self.assertTrue(files, out.getvalue())


class SignalSeatSyncExtraTests(TestCase):
    def test_membership_change_triggers_seat_sync(self):
        t = Tenant("SigSeat")
        Subscription.objects.create(
            organization=t.org,
            plan="pro",
            status=SubscriptionStatus.ACTIVE,
            gateway_subscription_id="sub_sig",
        )
        with patch("shifts.services.sync_subscription_seats") as sync:
            t.member("new@sig.com", CapabilityTier.STAFF)
            self.assertTrue(sync.called)
