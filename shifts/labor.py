"""Labor / scheduling partner adapters.

Shift OS owns *operational* shifts (opening/service/closing work). Employee
rosters come from workforce tools. This module syncs a read-only "who's on"
view from 7shifts, HotSchedules, Sling, and When I Work — without becoming a
scheduler itself.

``FakeLaborGateway`` drives local/dev/tests. Real gateways call each vendor's
HTTP API when credentials are present on ``IntegrationConnection``.
"""
from __future__ import annotations

import json
import logging
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone as dt_timezone
from typing import Protocol

from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime

logger = logging.getLogger(__name__)

LABOR_PROVIDERS = (
    "seven_shifts",
    "hotschedules",
    "sling",
    "wheniwork",
)

PROVIDER_LABELS = {
    "seven_shifts": "7shifts",
    "hotschedules": "HotSchedules",
    "sling": "Sling",
    "wheniwork": "When I Work",
}


class LaborError(Exception):
    """A labor-provider call failed (auth, network, or bad payload)."""


@dataclass(frozen=True)
class OnDutySlot:
    """One scheduled work block from an external labor system."""

    external_id: str
    employee_name: str
    employee_email: str
    role: str
    starts_at: datetime
    ends_at: datetime
    raw: dict


class LaborGateway(Protocol):
    provider: str

    def fetch_on_duty(
        self, *, location, secrets: dict, config: dict, window_start, window_end
    ) -> list[OnDutySlot]: ...


class FakeLaborGateway:
    """Deterministic roster for demos and tests (no network)."""

    provider = "fake"

    def fetch_on_duty(self, *, location, secrets: dict, config: dict, window_start, window_end):
        base = window_start.replace(minute=0, second=0, microsecond=0)
        names = config.get("demo_names") or ["Alex Rivera", "Sam Chen", "Jordan Lee"]
        roles = config.get("demo_roles") or ["Bartender", "Server", "Host"]
        slots = []
        for i, name in enumerate(names[:6]):
            start = base + timedelta(hours=i)
            slots.append(
                OnDutySlot(
                    external_id=f"fake-{location.pk}-{i}",
                    employee_name=name,
                    employee_email=f"{name.split()[0].lower()}@example.com",
                    role=roles[i % len(roles)],
                    starts_at=start,
                    ends_at=start + timedelta(hours=8),
                    raw={"source": "fake", "index": i},
                )
            )
        return slots


class _HttpLaborGateway:
    """Shared HTTP helpers for vendor adapters."""

    provider: str = ""
    timeout: float = 15.0

    def _request_bytes(self, url: str, *, headers: dict | None = None) -> tuple[int, bytes]:
        """GET with SSRF-safe egress (public IP pin, no redirect follow)."""
        import http.client
        import socket
        import ssl

        from .models import DomainError
        from .webhooks import validate_webhook_url

        try:
            target = validate_webhook_url(url)
        except DomainError as exc:
            raise LaborError(f"{self.provider} blocked URL: {exc}") from exc

        hdrs = {**(headers or {}), "Host": target.host}
        sock = None
        try:
            sock = socket.create_connection((target.ip, target.port), timeout=self.timeout)
            if target.scheme == "https":
                context = ssl.create_default_context()
                sock = context.wrap_socket(sock, server_hostname=target.host)
            conn = http.client.HTTPConnection(target.host, target.port, timeout=self.timeout)
            conn.sock = sock
            sock = None
            try:
                conn.request("GET", target.path, headers=hdrs)
                response = conn.getresponse()
                body = response.read()
                return response.status, body
            finally:
                conn.close()
        except OSError as exc:
            raise LaborError(f"{self.provider} unreachable: {exc}") from exc
        finally:
            if sock is not None:
                sock.close()

    def _get_json(self, url: str, *, headers: dict | None = None) -> dict | list:
        status, body = self._request_bytes(url, headers=headers)
        if status >= 400:
            detail = body.decode("utf-8", errors="replace")[:500]
            raise LaborError(f"{self.provider} HTTP {status}: {detail}")
        try:
            return json.loads(body.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise LaborError(f"{self.provider} returned non-JSON") from exc

    def _parse_dt(self, value) -> datetime:
        if isinstance(value, datetime):
            dt = value
        else:
            dt = parse_datetime(str(value).replace("Z", "+00:00")) if value else None
        if dt is None:
            raise LaborError(f"{self.provider}: could not parse datetime {value!r}")
        if timezone.is_naive(dt):
            dt = timezone.make_aware(dt, dt_timezone.utc)
        return dt


class SevenShiftsGateway(_HttpLaborGateway):
    """7shifts shifts list — https://api.7shifts.com/v2/company/{id}/shifts"""

    provider = "seven_shifts"

    def fetch_on_duty(self, *, location, secrets: dict, config: dict, window_start, window_end):
        token = (secrets or {}).get("api_key") or (secrets or {}).get("access_token")
        company_id = (config or {}).get("company_id") or (secrets or {}).get("company_id")
        if not token or not company_id:
            raise LaborError("7shifts requires api_key (or access_token) and company_id.")
        loc_id = (config or {}).get("location_id", "")
        params = {
            "start[gte]": window_start.isoformat(),
            "start[lte]": window_end.isoformat(),
            "limit": 200,
        }
        if loc_id:
            params["location_id"] = loc_id
        url = (
            f"https://api.7shifts.com/v2/company/{urllib.parse.quote(str(company_id))}/shifts?"
            + urllib.parse.urlencode(params)
        )
        data = self._get_json(
            url,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
                "User-Agent": "ShiftOS-Labor/1",
            },
        )
        rows = data.get("data", data) if isinstance(data, dict) else data
        slots = []
        for row in rows or []:
            user = row.get("user") or {}
            name = (
                f"{user.get('first_name', '')} {user.get('last_name', '')}".strip()
                or row.get("employee_name")
                or "Team member"
            )
            slots.append(
                OnDutySlot(
                    external_id=str(row.get("id") or row.get("uuid") or len(slots)),
                    employee_name=name,
                    employee_email=(user.get("email") or row.get("email") or ""),
                    role=(row.get("role") or {}).get("name")
                    if isinstance(row.get("role"), dict)
                    else str(row.get("role") or row.get("department") or ""),
                    starts_at=self._parse_dt(row.get("start") or row.get("start_time")),
                    ends_at=self._parse_dt(row.get("end") or row.get("end_time")),
                    raw=row if isinstance(row, dict) else {"value": row},
                )
            )
        return slots


class HotSchedulesGateway(_HttpLaborGateway):
    """HotSchedules schedule export (API base from settings only — never tenant config)."""

    provider = "hotschedules"

    def fetch_on_duty(self, *, location, secrets: dict, config: dict, window_start, window_end):
        token = (secrets or {}).get("api_key") or (secrets or {}).get("access_token")
        # Per-tenant ``api_base`` is ignored: it was an SSRF vector (INT1).
        base = getattr(
            settings, "HOTSCHEDULES_API_BASE", "https://www.hotschedules.com/hs/api"
        )
        store_id = (config or {}).get("store_id") or (secrets or {}).get("store_id")
        if not token or not store_id:
            raise LaborError("HotSchedules requires api_key and store_id.")
        params = urllib.parse.urlencode(
            {
                "storeId": store_id,
                "startDate": window_start.date().isoformat(),
                "endDate": window_end.date().isoformat(),
            }
        )
        url = f"{str(base).rstrip('/')}/schedule?{params}"
        data = self._get_json(
            url,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
                "User-Agent": "ShiftOS-Labor/1",
            },
        )
        rows = data.get("shifts", data.get("data", data)) if isinstance(data, dict) else data
        slots = []
        for row in rows or []:
            slots.append(
                OnDutySlot(
                    external_id=str(row.get("id") or row.get("shiftId") or len(slots)),
                    employee_name=str(
                        row.get("employeeName") or row.get("name") or "Team member"
                    ),
                    employee_email=str(row.get("email") or ""),
                    role=str(row.get("jobName") or row.get("position") or ""),
                    starts_at=self._parse_dt(row.get("startTime") or row.get("start")),
                    ends_at=self._parse_dt(row.get("endTime") or row.get("end")),
                    raw=row if isinstance(row, dict) else {"value": row},
                )
            )
        return slots


class SlingGateway(_HttpLaborGateway):
    """Sling calendar shifts — https://api.getsling.com/v1/..."""

    provider = "sling"

    def fetch_on_duty(self, *, location, secrets: dict, config: dict, window_start, window_end):
        token = (secrets or {}).get("api_key") or (secrets or {}).get("access_token")
        org_id = (config or {}).get("organization_id") or (secrets or {}).get("organization_id")
        if not token or not org_id:
            raise LaborError("Sling requires api_key and organization_id.")
        params = urllib.parse.urlencode(
            {
                "dates": f"{window_start.date().isoformat()}/{window_end.date().isoformat()}",
            }
        )
        url = f"https://api.getsling.com/v1/calendar/{urllib.parse.quote(str(org_id))}/shifts?{params}"
        data = self._get_json(
            url,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
                "User-Agent": "ShiftOS-Labor/1",
            },
        )
        rows = data if isinstance(data, list) else data.get("data", data.get("shifts", []))
        slots = []
        for row in rows or []:
            user = row.get("user") or {}
            name = (
                f"{user.get('name') or ''}".strip()
                or f"{user.get('firstname', '')} {user.get('lastname', '')}".strip()
                or "Team member"
            )
            slots.append(
                OnDutySlot(
                    external_id=str(row.get("id") or len(slots)),
                    employee_name=name,
                    employee_email=str(user.get("email") or ""),
                    role=str((row.get("position") or {}).get("name") or row.get("summary") or ""),
                    starts_at=self._parse_dt(row.get("dtstart") or row.get("start")),
                    ends_at=self._parse_dt(row.get("dtend") or row.get("end")),
                    raw=row if isinstance(row, dict) else {"value": row},
                )
            )
        return slots


class WhenIWorkGateway(_HttpLaborGateway):
    """When I Work shifts — https://api.wheniwork.com/2/shifts"""

    provider = "wheniwork"

    def fetch_on_duty(self, *, location, secrets: dict, config: dict, window_start, window_end):
        token = (secrets or {}).get("api_key") or (secrets or {}).get("access_token")
        if not token:
            raise LaborError("When I Work requires api_key (or access_token).")
        params = urllib.parse.urlencode(
            {
                "start": window_start.isoformat(),
                "end": window_end.isoformat(),
                "location_id": (config or {}).get("location_id", ""),
            }
        )
        url = f"https://api.wheniwork.com/2/shifts?{params}"
        data = self._get_json(
            url,
            headers={
                "W-Token": token,
                "Accept": "application/json",
                "User-Agent": "ShiftOS-Labor/1",
            },
        )
        rows = data.get("shifts", data.get("data", [])) if isinstance(data, dict) else data
        users = {
            u.get("id"): u
            for u in (data.get("users") or [] if isinstance(data, dict) else [])
            if isinstance(u, dict)
        }
        slots = []
        for row in rows or []:
            user = users.get(row.get("user_id"), {})
            name = (
                f"{user.get('first_name', '')} {user.get('last_name', '')}".strip()
                or row.get("employee_name")
                or "Team member"
            )
            slots.append(
                OnDutySlot(
                    external_id=str(row.get("id") or len(slots)),
                    employee_name=name,
                    employee_email=str(user.get("email") or ""),
                    role=str(row.get("position_name") or row.get("color") or ""),
                    starts_at=self._parse_dt(row.get("start_time") or row.get("start")),
                    ends_at=self._parse_dt(row.get("end_time") or row.get("end")),
                    raw=row if isinstance(row, dict) else {"value": row},
                )
            )
        return slots


_GATEWAYS: dict[str, LaborGateway] = {
    "seven_shifts": SevenShiftsGateway(),
    "hotschedules": HotSchedulesGateway(),
    "sling": SlingGateway(),
    "wheniwork": WhenIWorkGateway(),
    "fake": FakeLaborGateway(),
}


def get_labor_gateway(provider: str) -> LaborGateway:
    key = (provider or "").strip().lower()
    # Allow demo mode even when a real provider slug is configured.
    if getattr(settings, "LABOR_USE_FAKE", False) or key in ("", "fake"):
        return FakeLaborGateway()
    gateway = _GATEWAYS.get(key)
    if gateway is None:
        raise LaborError(f"Unknown labor provider: {provider!r}")
    return gateway


def list_labor_providers() -> list[dict]:
    return [
        {
            "id": pid,
            "label": PROVIDER_LABELS[pid],
            "required_secrets": _required_secrets(pid),
            "required_config": _required_config(pid),
        }
        for pid in LABOR_PROVIDERS
    ]


def _required_secrets(provider: str) -> list[str]:
    return {
        "seven_shifts": ["api_key"],
        "hotschedules": ["api_key"],
        "sling": ["api_key"],
        "wheniwork": ["api_key"],
    }.get(provider, ["api_key"])


def _required_config(provider: str) -> list[str]:
    return {
        "seven_shifts": ["company_id"],
        "hotschedules": ["store_id"],
        "sling": ["organization_id"],
        "wheniwork": ["location_id"],
    }.get(provider, [])
