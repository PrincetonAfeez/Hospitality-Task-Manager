"""Hospitality business-date helpers."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from .models import Location


def business_date_for(moment: datetime, location: Location) -> date:
    """The venue's operating date for an instant.

    Not the server's calendar date: with TIME_ZONE=UTC, 18:00 in San Francisco
    is already tomorrow. Hours before the venue's cutoff still belong to the
    previous night's service.
    """
    local = moment.astimezone(ZoneInfo(location.timezone))
    if local.time() < location.business_day_cutoff:
        return (local - timedelta(days=1)).date()
    return local.date()
