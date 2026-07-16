"""Hospitality business-date helpers."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.utils import timezone

from .models import Location


def local_now(location: Location) -> datetime:
    return timezone.now().astimezone(ZoneInfo(location.timezone))


def business_date_for(moment: datetime, location: Location) -> date:
    local = moment.astimezone(ZoneInfo(location.timezone))
    cutoff = location.business_day_cutoff
    if local.time() < cutoff:
        return (local - timedelta(days=1)).date()
    return local.date()


def local_datetime(location: Location, business_date: date, clock: time) -> datetime:
    return datetime.combine(business_date, clock, ZoneInfo(location.timezone))


def utc_datetime(location: Location, business_date: date, clock: time) -> datetime:
    return local_datetime(location, business_date, clock).astimezone(ZoneInfo("UTC"))
