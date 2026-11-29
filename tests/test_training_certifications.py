"""Training resources & certifications — module 6."""
from __future__ import annotations

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.utils import timezone

from shifts.enums import (
    ApiScope,
    CapabilityTier,
    CertificationState,
    TrainingResourceKind,
)
from shifts.models import (
    Certification,
    CertificationType,
    DomainError,
    Notification,
    OrganizationMembership,
)
from shifts.policies import InsufficientTier, NotAMember, require_org_tier
from shifts.selectors import certification_gaps
from shifts.services import (
    add_training_resource,
    issue_api_token,
    materialize_shift_tasks,
    record_certification,
    revoke_certification,
    sweep_certification_expiry,
)
from tests.factories import Tenant


def make_user(username):
    return get_user_model().objects.create_user(username, password="floor-pass-9871")


class TrainingResourceTests(TestCase):
    def setUp(self):
        self.t = Tenant("Train")
        self.manager = self.t.member("mgr@x.com", CapabilityTier.MANAGER)

    def test_video_requires_a_url(self):
        with self.assertRaises(ValidationError):
            add_training_resource(
                organization=self.t.org, actor=self.manager,
                title="How to stock", kind=TrainingResourceKind.VIDEO, url="",
            )

    def test_written_sop_requires_body(self):
        with self.assertRaises(ValidationError):
            add_training_resource(
                organization=self.t.org, actor=self.manager,
                title="SOP", kind=TrainingResourceKind.TEXT, body="  ",
            )

    def test_a_resource_attaches_to_template_items(self):
        item = self.t.item("Stock the wells")
        resource = add_training_resource(
            organization=self.t.org, actor=self.manager,
            title="Wells video", kind=TrainingResourceKind.VIDEO,
            url="https://example.com/v", template_item_ids=[item.id],
        )
        self.assertIn(resource, item.resources.all())

    def test_staff_cannot_add_resources(self):
        staff = self.t.member("staff@x.com", CapabilityTier.STAFF)
        with self.assertRaises(InsufficientTier):
            add_training_resource(
                organization=self.t.org, actor=staff, title="x",
                kind=TrainingResourceKind.LINK, url="https://example.com",
            )

    def test_resource_shows_on_the_task_card(self):
        item = self.t.item("Stock the wells")
        add_training_resource(
            organization=self.t.org, actor=self.manager, title="Stocking SOP video",
            kind=TrainingResourceKind.VIDEO, url="https://example.com/v",
            template_item_ids=[item.id],
        )
        materialize_shift_tasks(self.t.shift)
        client = self.client
        self.assertTrue(client.login(username="mgr@x.com", password="floor-pass-9871"))
        response = client.get(f"/locations/{self.t.location.id}/")
        self.assertContains(response, "Stocking SOP video")


class CertificationRecordingTests(TestCase):
    def setUp(self):
        self.t = Tenant("Cert")
        self.manager = self.t.member("mgr@x.com", CapabilityTier.MANAGER)
        self.staff = self.t.member("staff@x.com", CapabilityTier.STAFF)
        self.ctype = CertificationType.objects.create(
            organization=self.t.org, name="Food Handler", validity_days=365, is_required=True
        )

    def test_expiry_defaults_from_the_type(self):
        cert = record_certification(
            organization=self.t.org, actor=self.manager, user=self.staff,
            certification_type=self.ctype, issued_at=timezone.localdate(),
        )
        self.assertEqual(cert.expires_at, timezone.localdate() + timedelta(days=365))
        self.assertTrue(cert.is_valid())
        self.assertEqual(cert.state(), CertificationState.VALID)

    def test_a_type_with_no_validity_never_expires(self):
        forever = CertificationType.objects.create(organization=self.t.org, name="Owner cert")
        cert = record_certification(
            organization=self.t.org, actor=self.manager, user=self.staff,
            certification_type=forever, issued_at=timezone.localdate(),
        )
        self.assertIsNone(cert.expires_at)
        self.assertTrue(cert.is_valid())

    def test_staff_cannot_record(self):
        with self.assertRaises(InsufficientTier):
            record_certification(
                organization=self.t.org, actor=self.staff, user=self.staff,
                certification_type=self.ctype, issued_at=timezone.localdate(),
            )

    def test_a_type_from_another_org_is_refused(self):
        other = Tenant("CertB")
        other_type = CertificationType.objects.create(organization=other.org, name="X")
        with self.assertRaises(DomainError):
            record_certification(
                organization=self.t.org, actor=self.manager, user=self.staff,
                certification_type=other_type, issued_at=timezone.localdate(),
            )

    def test_revoke_requires_manager_and_is_not_repeatable(self):
        cert = record_certification(
            organization=self.t.org, actor=self.manager, user=self.staff,
            certification_type=self.ctype, issued_at=timezone.localdate(),
        )
        with self.assertRaises(InsufficientTier):
            revoke_certification(cert, actor=self.staff)
        revoke_certification(cert, actor=self.manager)
        cert.refresh_from_db()
        self.assertEqual(cert.state(), CertificationState.REVOKED)
        with self.assertRaises(DomainError):
            revoke_certification(cert, actor=self.manager)


class OrgTierTests(TestCase):
    def test_org_membership_grants_org_management(self):
        t = Tenant("OrgTier")
        owner = make_user("owner@x.com")
        OrganizationMembership.objects.create(
            user=owner, organization=t.org, capability_tier=CapabilityTier.OWNER
        )
        ctype = CertificationType.objects.create(organization=t.org, name="Alcohol")
        staff = t.member("s@x.com", CapabilityTier.STAFF)
        # An org owner with no per-location membership can still record certs.
        cert = record_certification(
            organization=t.org, actor=owner, user=staff,
            certification_type=ctype, issued_at=timezone.localdate(),
        )
        self.assertIsNotNone(cert.pk)

    def test_no_role_in_org_is_not_a_member(self):
        t = Tenant("OrgTier2")
        outsider = make_user("out@x.com")
        with self.assertRaises(NotAMember):
            require_org_tier(outsider, t.org, CapabilityTier.MANAGER)


class GapTests(TestCase):
    def setUp(self):
        self.t = Tenant("Gap")
        self.manager = self.t.member("mgr@x.com", CapabilityTier.MANAGER)
        self.staff = self.t.member("staff@x.com", CapabilityTier.STAFF)

    def test_required_cert_creates_a_gap_per_active_member(self):
        CertificationType.objects.create(
            organization=self.t.org, name="Food Handler", is_required=True
        )
        gaps = certification_gaps(self.t.location)
        self.assertEqual(len(gaps), 2)  # manager + staff

    def test_recording_closes_the_gap(self):
        ctype = CertificationType.objects.create(
            organization=self.t.org, name="Food Handler", validity_days=365, is_required=True
        )
        record_certification(
            organization=self.t.org, actor=self.manager, user=self.staff,
            certification_type=ctype, issued_at=timezone.localdate(),
        )
        gap_users = {g["user"].id for g in certification_gaps(self.t.location)}
        self.assertNotIn(self.staff.id, gap_users)
        self.assertIn(self.manager.id, gap_users)

    def test_an_expired_cert_is_still_a_gap(self):
        ctype = CertificationType.objects.create(
            organization=self.t.org, name="Food Handler", is_required=True
        )
        cert = record_certification(
            organization=self.t.org, actor=self.manager, user=self.staff,
            certification_type=ctype, issued_at=timezone.localdate() - timedelta(days=800),
        )
        Certification.objects.filter(pk=cert.pk).update(
            expires_at=timezone.localdate() - timedelta(days=1)
        )
        gap_users = {g["user"].id for g in certification_gaps(self.t.location)}
        self.assertIn(self.staff.id, gap_users)

    def test_non_required_types_do_not_create_gaps(self):
        CertificationType.objects.create(organization=self.t.org, name="Optional", is_required=False)
        self.assertEqual(certification_gaps(self.t.location), [])


class ExpirySweepTests(TestCase):
    def setUp(self):
        self.t = Tenant("Expiry")
        self.manager = self.t.member("mgr@x.com", CapabilityTier.MANAGER)
        self.staff = self.t.member("staff@x.com", CapabilityTier.STAFF)
        self.ctype = CertificationType.objects.create(
            organization=self.t.org, name="Food Handler", validity_days=365
        )

    def _expiring_cert(self, days):
        cert = record_certification(
            organization=self.t.org, actor=self.manager, user=self.staff,
            certification_type=self.ctype, issued_at=timezone.localdate(),
        )
        Certification.objects.filter(pk=cert.pk).update(
            expires_at=timezone.localdate() + timedelta(days=days)
        )
        return Certification.objects.get(pk=cert.pk)

    def test_a_cert_expiring_soon_warns_once(self):
        self._expiring_cert(10)
        Notification.objects.all().delete()
        self.assertEqual(sweep_certification_expiry(), 1)
        # Holder + manager notified.
        self.assertTrue(Notification.objects.filter(recipient=self.staff).exists())
        self.assertTrue(Notification.objects.filter(recipient=self.manager).exists())
        # Idempotent: a second sweep does not re-warn.
        self.assertEqual(sweep_certification_expiry(), 0)

    def test_a_cert_far_from_expiry_is_not_warned(self):
        self._expiring_cert(200)
        self.assertEqual(sweep_certification_expiry(), 0)

    def test_a_superseded_cert_is_not_warned(self):
        old = self._expiring_cert(10)
        # Renewal: a newer cert of the same type.
        record_certification(
            organization=self.t.org, actor=self.manager, user=self.staff,
            certification_type=self.ctype, issued_at=timezone.localdate() + timedelta(days=1),
        )
        Notification.objects.all().delete()
        # The old, soon-to-expire cert must not warn because it is superseded.
        self.assertEqual(sweep_certification_expiry(), 0)
        old.refresh_from_db()
        self.assertIsNotNone(old.expiry_warned_at)  # marked, but not notified
        self.assertFalse(Notification.objects.exists())


class ApiTests(TestCase):
    def setUp(self):
        self.t = Tenant("Api")
        self.owner = self.t.member("owner@x.com", CapabilityTier.OWNER)
        self.staff = self.t.member("staff@x.com", CapabilityTier.STAFF)
        self.ctype = CertificationType.objects.create(
            organization=self.t.org, name="Food Handler", validity_days=365
        )

    def _token(self, *scopes):
        _, secret = issue_api_token(
            location=self.t.location, owner=self.owner, name="t",
            scopes=list(scopes), actor=self.owner,
        )
        return secret

    def test_list_requires_the_read_scope(self):
        record_certification(
            organization=self.t.org, actor=self.owner, user=self.staff,
            certification_type=self.ctype, issued_at=timezone.localdate(),
        )
        wrong = self._token(ApiScope.READ_TASKS)
        self.assertEqual(
            self.client.get("/api/v1/certifications/", HTTP_AUTHORIZATION=f"Bearer {wrong}").status_code,
            403,
        )
        right = self._token(ApiScope.READ_CERTIFICATIONS)
        response = self.client.get("/api/v1/certifications/", HTTP_AUTHORIZATION=f"Bearer {right}")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()["results"]), 1)

    def test_create_and_revoke(self):
        self.assertTrue(self.client.login(username="owner@x.com", password="floor-pass-9871"))
        created = self.client.post(
            "/api/v1/certifications/",
            data={"user": self.staff.id, "certification_type": self.ctype.id,
                  "issued_at": str(timezone.localdate())},
            content_type="application/json",
        )
        self.assertEqual(created.status_code, 201)
        cert_id = created.json()["id"]
        revoked = self.client.post(f"/api/v1/certifications/{cert_id}/revoke/")
        self.assertEqual(revoked.status_code, 200)
        self.assertEqual(revoked.json()["state"], CertificationState.REVOKED)

    def test_tenant_isolation(self):
        other = Tenant("ApiOther")
        other_owner = other.member("o@x.com", CapabilityTier.OWNER)
        record_certification(
            organization=self.t.org, actor=self.owner, user=self.staff,
            certification_type=self.ctype, issued_at=timezone.localdate(),
        )
        _, secret = issue_api_token(
            location=other.location, owner=other_owner, name="t",
            scopes=[ApiScope.READ_CERTIFICATIONS], actor=other_owner,
        )
        response = self.client.get("/api/v1/certifications/", HTTP_AUTHORIZATION=f"Bearer {secret}")
        self.assertEqual(response.json()["results"], [])


class WebTests(TestCase):
    def setUp(self):
        self.t = Tenant("Web")
        self.manager = self.t.member("mgr@x.com", CapabilityTier.MANAGER)
        self.staff = self.t.member("staff@x.com", CapabilityTier.STAFF)
        CertificationType.objects.create(
            organization=self.t.org, name="Food Handler", validity_days=365, is_required=True
        )

    def test_certifications_page_shows_gaps(self):
        self.assertTrue(self.client.login(username="mgr@x.com", password="floor-pass-9871"))
        response = self.client.get(f"/locations/{self.t.location.id}/certifications/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Certification gaps")

    def test_record_over_http_closes_a_gap(self):
        ctype = CertificationType.objects.get(name="Food Handler")
        self.assertTrue(self.client.login(username="mgr@x.com", password="floor-pass-9871"))
        response = self.client.post(
            f"/locations/{self.t.location.id}/certifications/record/",
            {"user": self.staff.id, "certification_type": ctype.id,
             "issued_at": str(timezone.localdate())},
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(
            Certification.objects.filter(user=self.staff, certification_type=ctype).exists()
        )

    def test_staff_cannot_view_certifications(self):
        self.assertTrue(self.client.login(username="staff@x.com", password="floor-pass-9871"))
        response = self.client.get(f"/locations/{self.t.location.id}/certifications/")
        self.assertEqual(response.status_code, 403)

    def test_another_tenants_page_is_404(self):
        other = Tenant("WebOther")
        self.assertTrue(self.client.login(username="mgr@x.com", password="floor-pass-9871"))
        response = self.client.get(f"/locations/{other.location.id}/certifications/")
        self.assertEqual(response.status_code, 404)

    def test_the_dashboard_badges_the_gap_count(self):
        self.assertTrue(self.client.login(username="mgr@x.com", password="floor-pass-9871"))
        response = self.client.get(f"/locations/{self.t.location.id}/")
        self.assertContains(response, "badge-alert")
