"""Coverage for forms, selectors, and evidence validation."""
from __future__ import annotations

from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from shifts.enums import (
    CapabilityTier,
    EvidenceKind,
    EvidenceStatus,
    Priority,
    TaskState,
)
from shifts.evidence import validate_evidence
from shifts.forms import (
    AcceptInviteForm,
    InviteForm,
    NotificationPreferenceForm,
    ReasonForm,
    ShiftActionForm,
    SignupForm,
    SimulatedCardForm,
)
from shifts.models import CertificationType, CorrectiveAction
from shifts.selectors import (
    certification_gaps,
    current_shift_for,
    dashboard_context,
    open_corrective_actions,
    task_counts_for,
    visible_tasks_for,
)
from shifts.services import materialize_shift_tasks, notification_preference_for
from tests.factories import Tenant, make_user, photo_upload


class FormTests(TestCase):
    def test_signup_rejects_duplicate_email(self):
        make_user("taken@x.com", email="taken@x.com")
        form = SignupForm(
            data={
                "restaurant_name": "Cafe",
                "email": "taken@x.com",
                "password": "a-strong-password-99",
                "timezone_name": "America/Los_Angeles",
            }
        )
        self.assertFalse(form.is_valid())
        self.assertIn("email", form.errors)

    def test_signup_rejects_weak_password(self):
        form = SignupForm(
            data={
                "restaurant_name": "Cafe",
                "email": "new@x.com",
                "password": "123",
                "timezone_name": "America/Los_Angeles",
            }
        )
        self.assertFalse(form.is_valid())
        self.assertIn("password", form.errors)

    def test_signup_ok(self):
        form = SignupForm(
            data={
                "restaurant_name": "Cafe",
                "email": "owner@new.com",
                "password": "a-strong-password-99",
                "timezone_name": "America/Los_Angeles",
            }
        )
        self.assertTrue(form.is_valid())

    def test_reason_form_min_length(self):
        self.assertFalse(ReasonForm(data={"reason": "no"}).is_valid())
        self.assertTrue(ReasonForm(data={"reason": "yes ok"}).is_valid())

    def test_shift_action_reason_optional_unless_required(self):
        self.assertTrue(ShiftActionForm(data={}).is_valid())
        form = ShiftActionForm(data={}, requires_reason=True)
        self.assertFalse(form.is_valid())

    def test_invite_form_tiers(self):
        form = InviteForm(data={"email": "a@b.com", "capability_tier": CapabilityTier.MANAGER})
        self.assertTrue(form.is_valid())
        self.assertEqual(form.cleaned_data["capability_tier"], CapabilityTier.MANAGER)

    def test_accept_invite_password_validated(self):
        self.assertFalse(AcceptInviteForm(data={"password": "x"}).is_valid())
        self.assertTrue(
            AcceptInviteForm(data={"password": "a-strong-password-99", "name": "Pat"}).is_valid()
        )

    def test_simulated_card_shape(self):
        self.assertTrue(
            SimulatedCardForm(
                data={"card_number": "4242 4242 4242 4242", "exp": "12/30", "cvc": "123"}
            ).is_valid()
        )

    def test_notification_preference_form(self):
        user = make_user("prefs@x.com")
        pref = notification_preference_for(user)
        form = NotificationPreferenceForm(
            data={"daily_digest": False, "email_immediate": True}, instance=pref
        )
        self.assertTrue(form.is_valid())
        form.save()
        pref.refresh_from_db()
        self.assertFalse(pref.daily_digest)
        self.assertTrue(pref.email_immediate)


class EvidenceValidationTests(TestCase):
    def test_unknown_kind(self):
        check = validate_evidence(kind="nope")
        self.assertFalse(check.ok)

    def test_photo_requires_file(self):
        self.assertFalse(validate_evidence(kind=EvidenceKind.PHOTO).ok)

    def test_photo_accepts_jpeg(self):
        check = validate_evidence(kind=EvidenceKind.PHOTO, file=photo_upload())
        self.assertTrue(check.ok)
        self.assertEqual(check.status, EvidenceStatus.VALIDATED)

    def test_photo_rejects_non_image(self):
        from django.core.files.uploadedfile import SimpleUploadedFile

        bad = SimpleUploadedFile("x.bin", b"not-an-image", content_type="application/octet-stream")
        self.assertFalse(validate_evidence(kind=EvidenceKind.PHOTO, file=bad).ok)

    def test_temperature_requires_number(self):
        self.assertFalse(validate_evidence(kind=EvidenceKind.TEMPERATURE).ok)
        self.assertTrue(
            validate_evidence(kind=EvidenceKind.TEMPERATURE, numeric_value=38.5).ok
        )

    def test_numeric_requires_number(self):
        self.assertFalse(validate_evidence(kind=EvidenceKind.NUMERIC).ok)
        self.assertTrue(validate_evidence(kind=EvidenceKind.NUMERIC, numeric_value=1).ok)

    def test_text_and_signoff_require_note(self):
        self.assertFalse(validate_evidence(kind=EvidenceKind.TEXT).ok)
        self.assertTrue(validate_evidence(kind=EvidenceKind.TEXT, text_value=" ok ").ok)
        self.assertFalse(validate_evidence(kind=EvidenceKind.SIGN_OFF).ok)
        self.assertTrue(
            validate_evidence(kind=EvidenceKind.SIGN_OFF, text_value="Signed").ok
        )


class SelectorTests(TestCase):
    def setUp(self):
        self.t = Tenant("Select")
        self.manager = self.t.member("mgr@sel.com", CapabilityTier.MANAGER)
        self.staff = self.t.member("staff@sel.com", CapabilityTier.STAFF, stations=[self.t.bar])
        self.t.item("Bar wipe", stations=[self.t.bar])
        self.t.item("Kitchen wipe", stations=[self.t.kitchen])
        materialize_shift_tasks(self.t.shift)

    def test_current_shift_for(self):
        self.assertEqual(current_shift_for(self.t.location).pk, self.t.shift.pk)

    def test_visible_tasks_manager_sees_all(self):
        tasks = list(visible_tasks_for(self.manager, self.t.shift))
        self.assertEqual(len(tasks), 2)

    def test_visible_tasks_staff_station_scoped(self):
        titles = {t.title for t in visible_tasks_for(self.staff, self.t.shift)}
        self.assertIn("Bar wipe", titles)
        self.assertNotIn("Kitchen wipe", titles)

    def test_task_counts(self):
        tasks = visible_tasks_for(self.manager, self.t.shift)
        counts = task_counts_for(tasks)
        self.assertEqual(counts["total"], 2)
        self.assertGreaterEqual(counts["open"], 1)

    def test_dashboard_context_keys(self):
        ctx = dashboard_context(self.manager, self.t.location, self.t.shift)
        for key in (
            "tasks",
            "task_counts",
            "log_entries",
            "active_86",
            "incidents",
            "can_manage",
            "corrective_actions",
            "offline_conflicts",
        ):
            self.assertIn(key, ctx)
        self.assertTrue(ctx["can_manage"])

    def test_open_corrective_actions_and_cert_gaps(self):
        CorrectiveAction.objects.create(
            organization=self.t.org,
            location=self.t.location,
            title="Fix sink",
            severity=Priority.HIGH,
            raised_by=self.manager,
        )
        self.assertEqual(open_corrective_actions(self.t.location).count(), 1)
        CertificationType.objects.create(
            organization=self.t.org, name="Food handler", is_required=True
        )
        gaps = certification_gaps(self.t.location)
        self.assertGreaterEqual(len(gaps), 1)
