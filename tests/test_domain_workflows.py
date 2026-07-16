from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.utils import timezone

from shifts.enums import CapabilityTier, EvidenceKind, Priority, ShiftKind, ShiftState, TaskState
from shifts.models import (
    ChecklistTemplate,
    Location,
    Membership,
    Organization,
    Shift,
    ShiftTemplate,
    Station,
    TemplateItem,
)
from shifts.services import (
    attach_evidence,
    complete_task,
    create_or_update_86,
    freeze_handoff_packet,
    log_incident,
    materialize_shift_tasks,
    transition_shift,
)


class DomainWorkflowTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user("owner@example.com", password="shiftos-demo")
        self.org = Organization.objects.create(name="Demo Org")
        self.location = Location.objects.create(
            organization=self.org,
            name="Demo Bar",
            timezone="America/Los_Angeles",
        )
        self.station = Station.objects.create(
            organization=self.org,
            location=self.location,
            name="Bar",
            slug="bar",
        )
        self.membership = Membership.objects.create(
            organization=self.org,
            user=self.user,
            location=self.location,
            capability_tier=CapabilityTier.OWNER,
        )
        self.membership.stations.add(self.station)
        self.shift_template = ShiftTemplate.objects.create(
            organization=self.org,
            location=self.location,
            name="Dinner",
            kind=ShiftKind.SERVICE,
            starts_at_local="16:00",
            ends_at_local="23:00",
        )
        self.checklist = ChecklistTemplate.objects.create(
            organization=self.org,
            location=self.location,
            shift_template=self.shift_template,
            name="Opening",
            phase=ShiftState.OPENING,
        )
        self.item = TemplateItem.objects.create(
            organization=self.org,
            checklist=self.checklist,
            title="Ice wells filled",
            due_offset_minutes=15,
            blocks_phase_exit=True,
            evidence_kinds=[EvidenceKind.PHOTO],
            priority=Priority.HIGH,
        )
        self.item.stations.add(self.station)
        now = timezone.now()
        self.shift = Shift.objects.create(
            organization=self.org,
            location=self.location,
            template=self.shift_template,
            template_version=1,
            business_date=timezone.localdate(),
            kind=ShiftKind.SERVICE,
            local_start=now,
            local_end=now + timedelta(hours=7),
            utc_start=now,
            utc_end=now + timedelta(hours=7),
            manager=self.user,
        )

    def test_materialization_is_idempotent_and_pins_template_version(self):
        self.assertEqual(materialize_shift_tasks(self.shift), 1)
        self.assertEqual(materialize_shift_tasks(self.shift), 0)
        task = self.shift.tasks.get()
        self.assertEqual(task.pinned_template_version, 1)
        self.assertEqual(task.stations.get(), self.station)

    def test_evidence_required_completion_is_contingent_until_evidence_validates(self):
        materialize_shift_tasks(self.shift)
        task = self.shift.tasks.get()
        complete_task(task, actor=self.user)
        task.refresh_from_db()
        self.assertEqual(task.state, TaskState.COMPLETION_PENDING_EVIDENCE)

        attach_evidence(
            organization=self.org,
            location=self.location,
            actor=self.user,
            task=task,
            kind=EvidenceKind.PHOTO,
            text_value="Photo captured in demo",
        )
        task.refresh_from_db()
        self.assertEqual(task.state, TaskState.COMPLETED)

    def test_opening_guard_blocks_until_required_task_done(self):
        materialize_shift_tasks(self.shift)
        transition_shift(self.shift, "start_opening", actor=self.user)
        self.shift.refresh_from_db()
        with self.assertRaises(Exception):
            transition_shift(self.shift, "open_service", actor=self.user)

    def test_handoff_snapshot_includes_operating_intelligence(self):
        materialize_shift_tasks(self.shift)
        create_or_update_86(
            shift=self.shift,
            actor=self.user,
            item_name="Mint",
            state="low",
            station=self.station,
            reason="Running low",
        )
        log_incident(
            shift=self.shift,
            actor=self.user,
            summary="Delayed drinks at table 12",
            severity=Priority.HIGH,
        )
        packet = freeze_handoff_packet(self.shift, actor=self.user)
        self.assertEqual(packet.snapshot["active_86"][0]["item_name"], "Mint")
        self.assertEqual(packet.snapshot["incidents"][0]["summary"], "Delayed drinks at table 12")

    def test_dashboard_loads_for_member(self):
        materialize_shift_tasks(self.shift)
        transition_shift(self.shift, "start_opening", actor=self.user)
        client = Client()
        self.assertTrue(client.login(username="owner@example.com", password="shiftos-demo"))
        response = client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Ice wells filled")
