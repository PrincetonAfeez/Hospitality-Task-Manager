"""Shared test fixtures."""
from __future__ import annotations

import io
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone

from shifts.business_time import business_date_for
from shifts.enums import CapabilityTier, ShiftKind, TaskPhase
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


def photo_upload(name: str = "evidence.jpg", size: tuple[int, int] = (16, 16)) -> SimpleUploadedFile:
    """A genuinely decodable JPEG, since evidence validation decodes the bytes."""
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", size, (120, 140, 160)).save(buffer, format="JPEG")
    return SimpleUploadedFile(name, buffer.getvalue(), content_type="image/jpeg")


def make_user(username: str, **kwargs):
    return get_user_model().objects.create_user(username, password="floor-pass-9871", **kwargs)


class Tenant:
    """A whole tenant: org, location, stations, template, shift, memberships."""

    def __init__(self, name: str = "Org", tz: str = "America/Los_Angeles"):
        self.org = Organization.objects.create(name=name)
        self.location = Location.objects.create(
            organization=self.org, name=f"{name} Bar", timezone=tz
        )
        self.bar = Station.objects.create(
            organization=self.org, location=self.location, name="Bar", slug="bar"
        )
        self.kitchen = Station.objects.create(
            organization=self.org, location=self.location, name="Kitchen", slug="kitchen"
        )
        self.template = ShiftTemplate.objects.create(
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
            shift_template=self.template,
            name="Opening",
            phase=TaskPhase.OPENING,
        )
        now = timezone.now()
        self.shift = Shift.objects.create(
            organization=self.org,
            location=self.location,
            template=self.template,
            business_date=business_date_for(now, self.location),
            kind=ShiftKind.SERVICE,
            utc_start=now,
            utc_end=now + timedelta(hours=7),
        )

    def member(self, username: str, tier=CapabilityTier.STAFF, stations=None):
        user = make_user(username)
        membership = Membership.objects.create(
            organization=self.org, user=user, location=self.location, capability_tier=tier
        )
        if stations:
            membership.stations.set(stations)
        return user

    def item(self, title: str, *, stations=None, **kwargs) -> TemplateItem:
        item = TemplateItem.objects.create(
            organization=self.org, checklist=self.checklist, title=title, **kwargs
        )
        if stations:
            item.stations.set(stations)
        return item
