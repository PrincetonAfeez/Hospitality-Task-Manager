"""Team onboarding — module 10 (invitations + guided setup)."""
from __future__ import annotations

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import TestCase
from django.utils import timezone

from shifts.enums import CapabilityTier
from shifts.models import DomainError, Invitation, Membership
from shifts.services import (
    accept_invitation,
    invite_teammate,
    revoke_invitation,
    setup_progress,
)
from tests.factories import Tenant, make_user


class InviteServiceTests(TestCase):
    def setUp(self):
        self.t = Tenant("Invite Co")
        self.manager = self.t.member("mgr@x.com", CapabilityTier.MANAGER)

    def test_inviting_creates_a_pending_invite_and_emails_the_link(self):
        with self.captureOnCommitCallbacks(execute=True):  # deliver the queued email
            invite = invite_teammate(
                location=self.t.location, email="New@X.com", tier=CapabilityTier.STAFF,
                actor=self.manager,
            )
        self.assertEqual(invite.email, "new@x.com")  # normalized
        self.assertTrue(invite.is_pending)
        self.assertEqual(len(mail.outbox), 1)
        prefix, _sep, secret = invite.raw_token.partition(".")
        # Secret stays out of the URL path (access logs); email carries prefix + ?k=.
        self.assertIn(f"/invite/{prefix}/", mail.outbox[0].body)
        self.assertIn(secret, mail.outbox[0].body)
        self.assertNotIn(f"/invite/{invite.raw_token}/", mail.outbox[0].body)
        self.assertNotEqual(invite.token_hash, invite.raw_token)
        stored = Invitation.objects.get(pk=invite.pk)
        self.assertEqual(stored.token_prefix, prefix)
        self.assertTrue(stored.matches(secret))

    def test_staff_cannot_invite(self):
        staff = self.t.member("cook@x.com", CapabilityTier.STAFF)
        from shifts.policies import InsufficientTier

        with self.assertRaises(InsufficientTier):
            invite_teammate(
                location=self.t.location, email="x@x.com", tier=CapabilityTier.STAFF, actor=staff
            )

    def test_cannot_invite_an_existing_member(self):
        member = self.t.member("already@x.com", CapabilityTier.STAFF)
        member.email = "already@x.com"
        member.save(update_fields=["email"])
        with self.assertRaises(DomainError):
            invite_teammate(
                location=self.t.location, email="already@x.com",
                tier=CapabilityTier.STAFF, actor=self.manager,
            )

    def test_cannot_invite_an_owner(self):
        with self.assertRaises(DomainError):
            invite_teammate(
                location=self.t.location, email="boss@x.com",
                tier=CapabilityTier.OWNER, actor=self.manager,
            )

    def test_reinviting_refreshes_rather_than_duplicates(self):
        first = invite_teammate(
            location=self.t.location, email="dup@x.com", tier=CapabilityTier.STAFF, actor=self.manager
        )
        second = invite_teammate(
            location=self.t.location, email="dup@x.com", tier=CapabilityTier.MANAGER, actor=self.manager
        )
        self.assertEqual(
            Invitation.objects.filter(location=self.t.location, email="dup@x.com").count(), 1
        )
        self.assertNotEqual(first.raw_token, second.raw_token)
        self.assertNotEqual(first.token_hash, second.token_hash)
        self.assertEqual(second.capability_tier, CapabilityTier.MANAGER)


class AcceptInviteTests(TestCase):
    def setUp(self):
        self.t = Tenant("Accept Co")
        self.manager = self.t.member("mgr@x.com", CapabilityTier.MANAGER)

    def test_a_new_user_sets_a_password_and_becomes_a_member(self):
        invite = invite_teammate(
            location=self.t.location, email="new@x.com", tier=CapabilityTier.STAFF, actor=self.manager
        )
        user = accept_invitation(token=invite.raw_token, password="ferment-2026-xyz", name="New")
        self.assertTrue(
            Membership.objects.filter(user=user, location=self.t.location).exists()
        )
        invite.refresh_from_db()
        self.assertTrue(invite.is_accepted)

    def test_an_existing_user_just_gets_the_membership(self):
        existing = make_user("exist@x.com", email="exist@x.com")
        invite = invite_teammate(
            location=self.t.location, email="exist@x.com", tier=CapabilityTier.STAFF, actor=self.manager
        )
        user = accept_invitation(token=invite.raw_token)
        self.assertEqual(user.pk, existing.pk)
        self.assertTrue(Membership.objects.filter(user=existing, location=self.t.location).exists())

    def test_an_expired_invite_cannot_be_accepted(self):
        invite = invite_teammate(
            location=self.t.location, email="late@x.com", tier=CapabilityTier.STAFF, actor=self.manager
        )
        Invitation.objects.filter(pk=invite.pk).update(
            expires_at=timezone.now() - timedelta(days=1)
        )
        with self.assertRaises(DomainError):
            accept_invitation(token=invite.raw_token, password="ferment-2026-xyz")

    def test_a_revoked_invite_cannot_be_accepted(self):
        invite = invite_teammate(
            location=self.t.location, email="gone@x.com", tier=CapabilityTier.STAFF, actor=self.manager
        )
        revoke_invitation(invite, actor=self.manager)
        with self.assertRaises(DomainError):
            accept_invitation(token=invite.raw_token, password="ferment-2026-xyz")

    def test_accepting_over_http_logs_a_new_user_in(self):
        invite = invite_teammate(
            location=self.t.location, email="web@x.com", tier=CapabilityTier.STAFF, actor=self.manager
        )
        prefix, _sep, secret = invite.raw_token.partition(".")
        response = self.client.post(
            f"/invite/{prefix}/",
            {"password": "ferment-2026-xyz", "name": "Web", "k": secret},
        )
        self.assertRedirects(response, "/", fetch_redirect_response=False)
        self.assertTrue(get_user_model().objects.filter(username="web@x.com").exists())

    def test_existing_user_accept_requires_authentication(self):
        existing = make_user("exist2@x.com", email="exist2@x.com")
        invite = invite_teammate(
            location=self.t.location,
            email="exist2@x.com",
            tier=CapabilityTier.STAFF,
            actor=self.manager,
        )
        prefix, _sep, secret = invite.raw_token.partition(".")
        response = self.client.post(f"/invite/{prefix}/", {"k": secret})
        self.assertEqual(response.status_code, 302)
        self.assertIn("/accounts/login/", response["Location"])
        self.assertFalse(
            Membership.objects.filter(user=existing, location=self.t.location).exists()
        )
        self.client.force_login(existing)
        response = self.client.post(f"/invite/{prefix}/", {"k": secret})
        self.assertRedirects(response, "/", fetch_redirect_response=False)
        self.assertTrue(
            Membership.objects.filter(user=existing, location=self.t.location, is_active=True).exists()
        )

    def test_an_invalid_token_page_returns_410(self):
        response = self.client.get("/invite/not-a-real-token/")
        self.assertEqual(response.status_code, 410)

    def test_legacy_plaintext_accept_link_still_works(self):
        """Pre-hash invites emailed a bare secret; lookup hashes the whole string."""
        invite = invite_teammate(
            location=self.t.location, email="legacy@x.com", tier=CapabilityTier.STAFF,
            actor=self.manager,
        )
        legacy_secret = "legacy-urlsafe-secret-value-xyz"
        Invitation.objects.filter(pk=invite.pk).update(
            token_hash=Invitation._digest(legacy_secret),
        )
        user = accept_invitation(token=legacy_secret, password="ferment-2026-xyz", name="Legacy")
        self.assertTrue(
            Membership.objects.filter(user=user, location=self.t.location).exists()
        )


class TeamPageTests(TestCase):
    def setUp(self):
        self.t = Tenant("Team Co")
        self.manager = self.t.member("mgr@x.com", CapabilityTier.MANAGER)

    def test_manager_sees_the_team_page(self):
        self.assertTrue(self.client.login(username="mgr@x.com", password="floor-pass-9871"))
        response = self.client.get("/team/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Invite a teammate")

    def test_staff_is_forbidden(self):
        self.t.member("cook@x.com", CapabilityTier.STAFF)
        self.assertTrue(self.client.login(username="cook@x.com", password="floor-pass-9871"))
        response = self.client.get(f"/locations/{self.t.location.id}/team/")
        self.assertEqual(response.status_code, 403)

    def test_invite_over_http(self):
        self.assertTrue(self.client.login(username="mgr@x.com", password="floor-pass-9871"))
        with self.captureOnCommitCallbacks(execute=True):  # deliver the queued email
            response = self.client.post(
                f"/locations/{self.t.location.id}/team/invite/",
                {"email": "http@x.com", "capability_tier": CapabilityTier.STAFF},
            )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(Invitation.objects.filter(email="http@x.com").exists())
        self.assertEqual(len(mail.outbox), 1)


class SetupProgressTests(TestCase):
    def setUp(self):
        self.t = Tenant("Setup Co")
        self.owner = self.t.member("owner@x.com", CapabilityTier.OWNER)

    def test_progress_reflects_data(self):
        progress = setup_progress(self.t.location)
        self.assertFalse(progress["complete"])
        team_step = next(s for s in progress["steps"] if s["key"] == "team")
        self.assertFalse(team_step["done"])  # only one member so far

        self.t.member("cook@x.com", CapabilityTier.STAFF)
        self.t.item("Turn on the lights")  # a checklist item
        progress = setup_progress(self.t.location)
        team_step = next(s for s in progress["steps"] if s["key"] == "team")
        checklist_step = next(s for s in progress["steps"] if s["key"] == "checklist")
        self.assertTrue(team_step["done"])
        self.assertTrue(checklist_step["done"])
        self.assertGreater(progress["percent"], 0)
