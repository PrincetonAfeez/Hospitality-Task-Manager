"""AI shift summaries — module 12 (LLM adapter + handoff briefing)."""
from __future__ import annotations

from django.test import TestCase

from shifts.ai import FakeLLM, get_llm
from shifts.enums import CapabilityTier, IncidentCategory, Priority
from shifts.models import HandoffPacket
from shifts.services import freeze_handoff_packet, generate_handoff_summary, log_incident
from tests.factories import Tenant


class FakeLLMTests(TestCase):
    def test_the_default_provider_is_the_offline_fake(self):
        self.assertIsInstance(get_llm(), FakeLLM)

    def test_summary_reports_blockers_and_incidents(self):
        context = {
            "location": "The Grill",
            "business_date": "2026-07-19",
            "tasks": [{"state": "completed"}, {"state": "pending"}],
            "outstanding_blockers": [{"title": "Fryer down"}],
            "incidents": [{"summary": "Guest complaint"}],
            "active_86": [{"item_name": "Salmon"}],
            "carry_forward": [{"body": "Order more limes"}],
        }
        summary = FakeLLM().summarize_shift(context)
        self.assertIn("The Grill", summary)
        self.assertIn("Fryer down", summary)
        self.assertIn("Guest complaint", summary)
        self.assertIn("Salmon", summary)

    def test_a_clean_shift_reads_as_clean(self):
        summary = FakeLLM().summarize_shift(
            {"location": "Quiet Bar", "business_date": "2026-07-19", "tasks": []}
        )
        self.assertIn("clean handoff", summary.lower())


class HandoffSummaryServiceTests(TestCase):
    def setUp(self):
        self.t = Tenant("AI Co")
        from shifts.enums import ShiftState

        self.manager = self.t.member("mgr@x.com", CapabilityTier.MANAGER)
        log_incident(
            shift=self.t.shift, actor=self.manager, category=IncidentCategory.GENERAL,
            summary="Walk-in over temp", details="", severity=Priority.HIGH,
        )
        self.t.shift.state = ShiftState.CLOSED
        self.t.shift.save(update_fields=["state", "updated_at"])
        self.packet = freeze_handoff_packet(self.t.shift, actor=self.manager)

    def test_generating_stores_the_summary_and_grounds_it_in_the_snapshot(self):
        summary = generate_handoff_summary(self.packet, actor=self.manager)
        self.assertIn("Walk-in over temp", summary)
        self.packet.refresh_from_db()
        self.assertEqual(self.packet.ai_summary, summary)
        self.assertIsNotNone(self.packet.ai_summary_generated_at)

    def test_the_summary_is_cached_until_forced(self):
        first = generate_handoff_summary(self.packet)
        HandoffPacket.objects.filter(pk=self.packet.pk).update(ai_summary="STALE")
        self.packet.refresh_from_db()
        # Without force, the stored (stale) value is returned untouched.
        self.assertEqual(generate_handoff_summary(self.packet), "STALE")
        # With force, it is regenerated from the snapshot.
        regenerated = generate_handoff_summary(self.packet, force=True)
        self.assertNotEqual(regenerated, "STALE")
        self.assertIn("Walk-in over temp", regenerated)
        self.assertNotEqual(first, "STALE")

    def test_generate_over_http(self):
        self.assertTrue(self.client.login(username="mgr@x.com", password="floor-pass-9871"))
        response = self.client.post(f"/shifts/{self.t.shift.id}/handoff/summary/")
        self.assertEqual(response.status_code, 302)
        self.packet.refresh_from_db()
        self.assertTrue(self.packet.ai_summary)

    def test_only_managers_can_generate(self):
        self.t.member("cook@x.com", CapabilityTier.STAFF)
        self.assertTrue(self.client.login(username="cook@x.com", password="floor-pass-9871"))
        response = self.client.post(f"/shifts/{self.t.shift.id}/handoff/summary/")
        self.assertEqual(response.status_code, 403)
