from __future__ import annotations

from datetime import timezone as dt_timezone
from datetime import time, timedelta

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from shifts.business_time import local_datetime
from shifts.enums import CapabilityTier, EvidenceKind, Priority, ShiftKind, ShiftState
from shifts.models import (
    ChecklistTemplate,
    DataRetentionPolicy,
    Location,
    Membership,
    NotificationPolicy,
    Organization,
    ServiceStandard,
    Shift,
    ShiftTemplate,
    Station,
    TemplateItem,
)
from shifts.services import create_log_entry, create_or_update_86, log_incident, materialize_shift_tasks


class Command(BaseCommand):
    help = "Create a realistic demo restaurant, user, templates, and active shift."

    def handle(self, *args, **options):
        User = get_user_model()
        with transaction.atomic():
            owner, _ = User.objects.get_or_create(
                username="owner@example.com",
                defaults={"email": "owner@example.com", "first_name": "Maya", "last_name": "Rivera"},
            )
            owner.set_password("shiftos-demo")
            owner.is_staff = True
            owner.is_superuser = True
            owner.save()

            org, _ = Organization.objects.get_or_create(name="North Star Hospitality")
            location, _ = Location.objects.get_or_create(
                organization=org,
                name="North Star Bar",
                defaults={
                    "timezone": "America/Los_Angeles",
                    "address": "114 Market Street, San Francisco, CA",
                },
            )

            station_names = ["Bar", "Floor", "Host", "Kitchen", "Manager"]
            stations = {}
            for name in station_names:
                stations[name], _ = Station.objects.get_or_create(
                    organization=org,
                    location=location,
                    slug=name.lower(),
                    defaults={"name": name},
                )

            membership, _ = Membership.objects.get_or_create(
                organization=org,
                user=owner,
                location=location,
                defaults={"capability_tier": CapabilityTier.OWNER, "title": "Owner"},
            )
            membership.capability_tier = CapabilityTier.OWNER
            membership.save()
            membership.stations.set(stations.values())

            template, _ = ShiftTemplate.objects.get_or_create(
                organization=org,
                location=location,
                name="Dinner Service",
                version=1,
                defaults={
                    "kind": ShiftKind.SERVICE,
                    "starts_at_local": time(16, 0),
                    "ends_at_local": time(23, 30),
                },
            )

            opening, _ = ChecklistTemplate.objects.get_or_create(
                organization=org,
                location=location,
                shift_template=template,
                name="Dinner Opening",
                version=1,
                defaults={"phase": ShiftState.OPENING},
            )
            service, _ = ChecklistTemplate.objects.get_or_create(
                organization=org,
                location=location,
                shift_template=template,
                name="Service Run",
                version=1,
                defaults={"phase": ShiftState.OPEN},
            )
            closing, _ = ChecklistTemplate.objects.get_or_create(
                organization=org,
                location=location,
                shift_template=template,
                name="Dinner Closing",
                version=1,
                defaults={"phase": ShiftState.CLOSING},
            )

            self._item(org, opening, "Set patio and heaters", stations["Floor"], 0, blocks=True)
            self._item(org, opening, "Ice wells filled", stations["Bar"], 15, blocks=True, evidence=[EvidenceKind.PHOTO])
            self._item(org, opening, "Line temp log", stations["Kitchen"], 20, blocks=True, evidence=[EvidenceKind.TEMPERATURE])
            self._item(org, service, "Bathroom check", stations["Floor"], 90, priority=Priority.HIGH)
            self._item(org, service, "Manager table touches", stations["Manager"], 120, priority=Priority.HIGH)
            self._item(org, closing, "Close cash drawer", stations["Manager"], 420, blocks=True, evidence=[EvidenceKind.TEXT], verify=True)
            self._item(org, closing, "Break down bar wells", stations["Bar"], 435, blocks=True)
            self._item(org, closing, "Walk cooler locked", stations["Kitchen"], 450, blocks=True, evidence=[EvidenceKind.PHOTO])

            today = timezone.localdate()
            start = local_datetime(location, today, template.starts_at_local)
            end = local_datetime(location, today, template.ends_at_local)
            shift, created = Shift.objects.get_or_create(
                organization=org,
                location=location,
                business_date=today,
                kind=ShiftKind.SERVICE,
                defaults={
                    "template": template,
                    "template_version": template.version,
                    "local_start": start,
                    "local_end": end,
                    "utc_start": start.astimezone(dt_timezone.utc),
                    "utc_end": end.astimezone(dt_timezone.utc),
                    "manager": owner,
                },
            )
            materialize_shift_tasks(shift)
            if created:
                shift.start_opening(actor=owner)
                shift.save()

            ServiceStandard.objects.get_or_create(
                organization=org,
                location=location,
                name="First drinks within 7 minutes",
                defaults={"threshold_seconds": 420, "station": stations["Floor"]},
            )
            NotificationPolicy.objects.get_or_create(
                organization=org,
                location=location,
                name="Default floor policy",
                defaults={"rules": {"overdue_escalation_minutes": 15, "quiet_hours": False}},
            )
            DataRetentionPolicy.objects.get_or_create(organization=org, location=location)

            if created:
                create_log_entry(
                    shift=shift,
                    actor=owner,
                    category="note",
                    body="Private event in the lounge at 7:30. Keep two high-tops open.",
                    severity=Priority.MEDIUM,
                    carry_forward=True,
                )
                create_or_update_86(
                    shift=shift,
                    actor=owner,
                    item_name="Blood orange syrup",
                    state="low",
                    station=stations["Bar"],
                    reason="Prep batch running low",
                    expected_return=timezone.now() + timedelta(hours=2),
                )
                log_incident(
                    shift=shift,
                    actor=owner,
                    summary="VIP party requested booth 6",
                    details="Host stand has the note. Manager touch after entrees.",
                    severity=Priority.MEDIUM,
                )

        self.stdout.write(self.style.SUCCESS("Demo ready: owner@example.com / shiftos-demo"))

    def _item(
        self,
        org,
        checklist,
        title,
        station,
        offset,
        *,
        priority=Priority.MEDIUM,
        blocks=False,
        evidence=None,
        verify=False,
    ):
        item, _ = TemplateItem.objects.get_or_create(
            organization=org,
            checklist=checklist,
            title=title,
            defaults={
                "due_offset_minutes": offset,
                "priority": priority,
                "blocks_phase_exit": blocks,
                "evidence_kinds": list(evidence or []),
                "requires_verification": verify,
                "sort_order": offset,
            },
        )
        item.stations.set([station])
        return item
