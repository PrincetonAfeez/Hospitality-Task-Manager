"""Fill remaining coverage gaps: commands, billing edges, admin, ASGI/WSGI."""
from __future__ import annotations

from io import StringIO
from unittest.mock import MagicMock, patch

from django.contrib.admin.sites import AdminSite
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings

from shifts.enums import SubscriptionStatus
from shifts.models import Subscription
from shifts.services import sync_subscription_seats
from tests.factories import Tenant, make_user


class ManagementCommandGapTests(TestCase):
    def test_export_tenant_missing_org(self):
        with self.assertRaises(CommandError):
            call_command("export_tenant", "999999", stdout=StringIO())

    def test_export_tenant_writes_file(self):
        t = Tenant("ExpCmd")
        import tempfile
        import os

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "out.json")
            call_command("export_tenant", str(t.org.id), f"--output={path}", stdout=StringIO())
            self.assertTrue(os.path.exists(path))
            self.assertGreater(os.path.getsize(path), 10)

    def test_delete_tenant_missing_org(self):
        with self.assertRaises(CommandError):
            call_command("delete_tenant", "999999", "--reason", "x", "--yes", stdout=StringIO())

    def test_delete_tenant_aborts_on_name_mismatch(self):
        t = Tenant("DelAbort")
        with patch("builtins.input", return_value="wrong-name"):
            out = StringIO()
            err = StringIO()
            call_command(
                "delete_tenant",
                str(t.org.id),
                "--reason",
                "owner asked",
                stdout=out,
                stderr=err,
            )
        self.assertTrue(Subscription.objects.filter(organization=t.org).count() >= 0)
        from shifts.models import Organization

        self.assertTrue(Organization.objects.filter(pk=t.org.pk).exists())


class BillingSeatSyncGapTests(TestCase):
    def test_sync_seats_noop_when_not_stripe(self):
        t = Tenant("SeatNoop")
        sub = Subscription.objects.create(
            organization=t.org,
            plan="pro",
            status=SubscriptionStatus.ACTIVE,
            gateway_subscription_id="sub_x",
        )
        with override_settings(BILLING_GATEWAY="fake"):
            sync_subscription_seats(sub)  # no raise

    def test_sync_seats_calls_gateway_on_stripe(self):
        t = Tenant("SeatStripe")
        sub = Subscription.objects.create(
            organization=t.org,
            plan="pro",
            status=SubscriptionStatus.ACTIVE,
            gateway_subscription_id="sub_y",
        )
        gateway = MagicMock()
        with override_settings(BILLING_GATEWAY="stripe"):
            with patch("shifts.services.get_gateway", return_value=gateway):
                sync_subscription_seats(sub, enqueue_retry=False)
        gateway.update_subscription_quantity.assert_called_once()


class AdminReadonlyGapTests(TestCase):
    def test_subscription_readonly_for_staff(self):
        from shifts.admin import SubscriptionAdmin
        from shifts.models import Subscription as SubModel

        staff = make_user("staff@admingap.com")
        staff.is_staff = True
        staff.save()
        admin = SubscriptionAdmin(SubModel, AdminSite())
        req = RequestFactory().get("/admin/")
        req.user = staff
        fields = admin.get_readonly_fields(req)
        self.assertIn("status", fields)
        self.assertFalse(admin.has_add_permission(req))
        self.assertFalse(admin.has_delete_permission(req))

    def test_subscription_trialing_save_requires_trial_ends(self):
        from django.core.exceptions import ValidationError

        from shifts.admin import SubscriptionAdmin
        from shifts.models import Subscription as SubModel

        t = Tenant("AdminTrial")
        su = make_user("su@admingap.com")
        su.is_staff = True
        su.is_superuser = True
        su.save()
        admin = SubscriptionAdmin(SubModel, AdminSite())
        req = RequestFactory().get("/admin/")
        req.user = su
        obj = Subscription(
            organization=t.org,
            plan="pro",
            status=SubscriptionStatus.TRIALING,
            trial_ends_at=None,
        )
        with self.assertRaises(ValidationError):
            admin.save_model(req, obj, form=None, change=False)


class AiProviderGapTests(SimpleTestCase):
    @override_settings(AI_PROVIDER="anthropic")
    def test_get_llm_anthropic(self):
        from shifts.ai import AnthropicLLM, get_llm

        self.assertIsInstance(get_llm(), AnthropicLLM)


class AsgiWsgiImportTests(SimpleTestCase):
    def test_asgi_application_imports(self):
        from config.asgi import application

        self.assertIsNotNone(application)

    def test_wsgi_application_imports(self):
        from config.wsgi import application

        self.assertIsNotNone(application)
