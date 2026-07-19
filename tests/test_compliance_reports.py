"""PDF compliance reports — module 5."""
from __future__ import annotations


from django.test import TestCase

from shifts.analytics import Window
from shifts.enums import CapabilityTier, EvidenceKind, ExportKind, Priority, RunState, TaskState
from shifts.models import EvidenceArtifact, ExportRun, TaskInstance
from shifts.reports import build_compliance_pdf, compliance_report_count
from shifts.services import (
    generate_export,
    log_incident,
    materialize_shift_tasks,
    raise_corrective_action,
)
from tests.factories import Tenant


def _seed_activity(t, manager):
    t.item("Ice")
    t.item("Temp")
    materialize_shift_tasks(t.shift)
    tasks = list(t.shift.tasks.order_by("id"))
    TaskInstance.objects.filter(pk=tasks[0].pk).update(state=TaskState.COMPLETED)
    TaskInstance.objects.filter(pk=tasks[1].pk).update(state=TaskState.COMPLETED, was_late=True)
    EvidenceArtifact.objects.create(
        organization=t.org, location=t.location, task=tasks[0],
        kind=EvidenceKind.TEMPERATURE, numeric_value=38,
    )
    log_incident(shift=t.shift, actor=manager, summary="Fryer overheating", severity=Priority.CRITICAL)
    raise_corrective_action(location=t.location, actor=manager, title="Deep clean hood")


class PdfBuildTests(TestCase):
    def setUp(self):
        self.t = Tenant("Pdf")
        self.manager = self.t.member("mgr@x.com", CapabilityTier.MANAGER)

    def test_an_empty_location_still_produces_a_valid_pdf(self):
        pdf = build_compliance_pdf(self.t.location)
        self.assertTrue(pdf.startswith(b"%PDF"))
        self.assertGreater(len(pdf), 1000)

    def test_a_populated_report_is_larger_and_valid(self):
        _seed_activity(self.t, self.manager)
        pdf = build_compliance_pdf(self.t.location, window=Window.trailing(days=30))
        self.assertTrue(pdf.startswith(b"%PDF"))
        # More content than the empty case.
        self.assertGreater(len(pdf), len(build_compliance_pdf(Tenant("Empty").location)))

    def test_report_count_reflects_documented_items(self):
        _seed_activity(self.t, self.manager)
        # 1 incident + 1 CAPA raised manually + 1 CAPA auto-raised by the critical
        # incident = 3 documented items.
        count = compliance_report_count(self.t.location, Window.trailing(days=30))
        self.assertEqual(count, 3)


class ExportPipelineTests(TestCase):
    """The async ExportRun path renders a PDF artifact, reusing the pipeline."""

    def setUp(self):
        self.t = Tenant("ExpPdf")
        self.manager = self.t.member("mgr@x.com", CapabilityTier.MANAGER)
        _seed_activity(self.t, self.manager)

    def test_generate_export_writes_a_pdf_artifact(self):
        run = ExportRun.objects.create(
            organization=self.t.org, location=self.t.location,
            kind=ExportKind.COMPLIANCE_REPORT, params={"days": 30},
            status=RunState.PENDING, created_by=self.manager,
        )
        generate_export(run)
        run.refresh_from_db()
        self.assertEqual(run.status, RunState.SUCCEEDED)
        self.assertTrue(run.artifact.name.endswith(".pdf"))
        run.artifact.open("rb")
        try:
            head = run.artifact.read(5)
        finally:
            run.artifact.close()
        self.assertTrue(head.startswith(b"%PDF"))

    def test_a_bad_since_param_is_rejected_at_request_time(self):
        from shifts.models import DomainError
        from shifts.services import request_export

        with self.assertRaises(DomainError):
            request_export(
                location=self.t.location, actor=self.manager,
                kind=ExportKind.COMPLIANCE_REPORT, params={"since": "not-a-date"},
            )


class WebDownloadTests(TestCase):
    def setUp(self):
        self.t = Tenant("Web")
        self.manager = self.t.member("mgr@x.com", CapabilityTier.MANAGER)
        self.t.member("staff@x.com", CapabilityTier.STAFF)
        _seed_activity(self.t, self.manager)

    def test_manager_downloads_a_pdf(self):
        self.assertTrue(self.client.login(username="mgr@x.com", password="floor-pass-9871"))
        response = self.client.get(f"/locations/{self.t.location.id}/compliance.pdf")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertIn("attachment", response["Content-Disposition"])
        self.assertTrue(response.content.startswith(b"%PDF"))

    def test_staff_cannot_download(self):
        self.assertTrue(self.client.login(username="staff@x.com", password="floor-pass-9871"))
        response = self.client.get(f"/locations/{self.t.location.id}/compliance.pdf")
        self.assertEqual(response.status_code, 403)

    def test_another_tenants_report_is_404(self):
        other = Tenant("WebOther")
        self.assertTrue(self.client.login(username="mgr@x.com", password="floor-pass-9871"))
        response = self.client.get(f"/locations/{other.location.id}/compliance.pdf")
        self.assertEqual(response.status_code, 404)

    def test_the_scorecard_links_to_the_pdf(self):
        self.assertTrue(self.client.login(username="mgr@x.com", password="floor-pass-9871"))
        response = self.client.get(f"/locations/{self.t.location.id}/scorecard/")
        self.assertContains(response, "compliance.pdf")
