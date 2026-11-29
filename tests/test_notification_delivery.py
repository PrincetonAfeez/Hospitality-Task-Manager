"""Notification delivery — module 8 (email immediate + daily digest)."""
from __future__ import annotations

from datetime import timedelta

from django.core import mail
from django.test import TestCase
from django.utils import timezone

from shifts.enums import (
    CapabilityTier,
    CorrectiveActionState,
    NotificationVerb,
    Priority,
    ResolutionState,
)
from shifts.models import (
    CertificationType,
    CorrectiveAction,
    Incident,
    NotificationPreference,
)
from shifts.services import (
    build_user_digest,
    notification_preference_for,
    notify_managers,
    send_all_daily_digests,
    send_daily_digest,
)
from tests.factories import Tenant


def _manager_with_email(tenant: Tenant, username: str, email: str):
    user = tenant.member(username, CapabilityTier.MANAGER)
    user.email = email
    user.save(update_fields=["email"])
    return user


def _overdue_capa(tenant: Tenant, title: str = "Fix the walk-in seal"):
    return CorrectiveAction.objects.create(
        organization=tenant.org,
        location=tenant.location,
        title=title,
        severity=Priority.HIGH,
        state=CorrectiveActionState.OPEN,
        due_at=timezone.now() - timedelta(days=1),
    )


def _open_incident(tenant: Tenant, summary: str = "Guest slipped near the bar"):
    return Incident.objects.create(
        organization=tenant.org,
        location=tenant.location,
        shift=tenant.shift,
        summary=summary,
        severity=Priority.HIGH,
        state=ResolutionState.OPEN,
    )


def _required_cert(tenant: Tenant, name: str = "Food Handler"):
    return CertificationType.objects.create(
        organization=tenant.org, name=name, is_required=True, is_active=True
    )


class DigestBuildTests(TestCase):
    def setUp(self):
        self.t = Tenant("Digest Co")
        self.manager = _manager_with_email(self.t, "mgr@x.com", "mgr@x.com")

    def test_digest_collects_overdue_capa_incident_and_cert_gap(self):
        _overdue_capa(self.t)
        _open_incident(self.t)
        _required_cert(self.t)  # nobody holds it -> the manager is a gap

        digest = build_user_digest(self.manager)

        self.assertGreater(digest["item_count"], 0)
        self.assertEqual(len(digest["sections"]), 1)
        section = digest["sections"][0]
        self.assertEqual(len(section["overdue_capas"]), 1)
        self.assertEqual(len(section["open_incidents"]), 1)
        self.assertTrue(section["cert_gaps"])

    def test_an_open_but_not_yet_overdue_capa_is_not_counted(self):
        CorrectiveAction.objects.create(
            organization=self.t.org, location=self.t.location, title="Later",
            state=CorrectiveActionState.OPEN, due_at=timezone.now() + timedelta(days=3),
        )
        digest = build_user_digest(self.manager)
        self.assertEqual(digest["item_count"], 0)

    def test_cert_gaps_are_hidden_from_non_managers(self):
        _required_cert(self.t)
        staff = self.t.member("cook@x.com", CapabilityTier.STAFF)
        staff.email = "cook@x.com"
        staff.save(update_fields=["email"])
        digest = build_user_digest(staff)
        # A cook sees no certification-gap section (who lacks a credential is a
        # manager-only view), so a gap-only backlog is empty for them.
        self.assertEqual(digest["sections"], [])


class DigestSendTests(TestCase):
    def setUp(self):
        self.t = Tenant("Send Co")
        self.manager = _manager_with_email(self.t, "mgr@x.com", "mgr@x.com")

    def test_send_daily_digest_emails_a_manager_with_backlog(self):
        _overdue_capa(self.t)
        sent = send_daily_digest(self.manager)
        self.assertTrue(sent)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("briefing", mail.outbox[0].subject)
        self.assertIn("Fix the walk-in seal", mail.outbox[0].body)
        self.assertEqual(mail.outbox[0].to, ["mgr@x.com"])

    def test_digest_is_skipped_when_there_is_nothing_to_report(self):
        self.assertFalse(send_daily_digest(self.manager))
        self.assertEqual(len(mail.outbox), 0)

    def test_digest_is_skipped_for_a_user_without_an_email(self):
        no_email = self.t.member("noemail@x.com", CapabilityTier.MANAGER)
        _overdue_capa(self.t)
        self.assertFalse(send_daily_digest(no_email))
        self.assertEqual(len(mail.outbox), 0)

    def test_send_all_respects_opt_out(self):
        other = _manager_with_email(self.t, "mgr2@x.com", "mgr2@x.com")
        _overdue_capa(self.t)
        NotificationPreference.objects.create(user=other, daily_digest=False)

        sent = send_all_daily_digests()

        self.assertEqual(sent, 1)  # only the opted-in manager
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["mgr@x.com"])


class ImmediateEmailTests(TestCase):
    """Immediate per-event email is opt-in; default is silent (back-compat)."""

    def setUp(self):
        self.t = Tenant("Immediate Co")
        self.manager = _manager_with_email(self.t, "mgr@x.com", "mgr@x.com")

    def test_urgent_verb_is_not_emailed_by_default(self):
        with self.captureOnCommitCallbacks(execute=True):
            notify_managers(
                self.t.location, NotificationVerb.ESCALATED, None, self.t.shift, "Escalated!"
            )
        self.assertEqual(len(mail.outbox), 0)

    def test_urgent_verb_is_emailed_to_an_opted_in_user(self):
        NotificationPreference.objects.create(user=self.manager, email_immediate=True)
        with self.captureOnCommitCallbacks(execute=True):
            notify_managers(
                self.t.location, NotificationVerb.ESCALATED, None, self.t.shift, "Escalated!"
            )
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("Escalated!", mail.outbox[0].body)

    def test_a_non_urgent_verb_never_emails_immediately(self):
        NotificationPreference.objects.create(user=self.manager, email_immediate=True)
        with self.captureOnCommitCallbacks(execute=True):
            notify_managers(
                self.t.location, NotificationVerb.HANDOFF_READY, None, self.t.shift, "Handoff"
            )
        self.assertEqual(len(mail.outbox), 0)


class PreferenceTests(TestCase):
    def setUp(self):
        self.t = Tenant("Pref Co")
        self.manager = self.t.member("mgr@x.com", CapabilityTier.MANAGER)

    def test_defaults_are_digest_on_immediate_off(self):
        pref = notification_preference_for(self.manager)
        self.assertTrue(pref.daily_digest)
        self.assertFalse(pref.email_immediate)

    def test_settings_page_saves_preferences(self):
        self.assertTrue(self.client.login(username="mgr@x.com", password="floor-pass-9871"))
        response = self.client.post(
            "/settings/notifications/", {"email_immediate": "on"}  # daily_digest unchecked
        )
        self.assertRedirects(response, "/settings/notifications/")
        pref = NotificationPreference.objects.get(user=self.manager)
        self.assertTrue(pref.email_immediate)
        self.assertFalse(pref.daily_digest)
