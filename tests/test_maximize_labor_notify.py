"""Maximize coverage: labor HTTP gateways + notify channels + industry packs."""
from __future__ import annotations

import io
import json
import urllib.error
from datetime import datetime, timedelta, timezone as dt_timezone
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from shifts.industry_packs import INDUSTRY_PACKS, pack_choices, resolve_pack
from shifts.labor import (
    FakeLaborGateway,
    HotSchedulesGateway,
    LaborError,
    SevenShiftsGateway,
    SlingGateway,
    WhenIWorkGateway,
    _HttpLaborGateway,
    get_labor_gateway,
    list_labor_providers,
)
from shifts.notify_channels import NotifyChannelError, send_sms, send_web_push
from tests.factories import Tenant


class IndustryPackTests(SimpleTestCase):
    def test_every_pack_resolves_and_has_items(self):
        for key in INDUSTRY_PACKS:
            pack = resolve_pack(key)
            self.assertEqual(pack["label"], INDUSTRY_PACKS[key]["label"])
            self.assertTrue(pack["items"])
            self.assertTrue(pack["shift_name"])

    def test_unknown_and_blank_fall_back_to_default(self):
        self.assertIs(resolve_pack(None), INDUSTRY_PACKS["default"])
        self.assertIs(resolve_pack(""), INDUSTRY_PACKS["default"])
        self.assertIs(resolve_pack("nope"), INDUSTRY_PACKS["default"])
        self.assertIs(resolve_pack("  BAR  "), INDUSTRY_PACKS["bar"])

    def test_pack_choices_excludes_default(self):
        keys = [k for k, _ in pack_choices()]
        self.assertNotIn("default", keys)
        self.assertIn("full_service", keys)
        self.assertIn("cafe", keys)


class NotifyChannelTests(SimpleTestCase):
    def test_sms_rejects_empty(self):
        self.assertFalse(send_sms(to="", body="hi"))
        self.assertFalse(send_sms(to="+1", body=""))
        self.assertFalse(send_sms(to="  ", body="  "))

    @override_settings(SMS_BACKEND="fake")
    def test_sms_fake_logs_and_succeeds(self):
        self.assertTrue(send_sms(to="+15551234567", body="hello floor"))

    @override_settings(
        SMS_BACKEND="twilio",
        TWILIO_ACCOUNT_SID="",
        TWILIO_AUTH_TOKEN="",
        TWILIO_FROM_NUMBER="",
    )
    def test_twilio_missing_creds(self):
        with self.assertRaises(NotifyChannelError):
            send_sms(to="+15551234567", body="x")

    @override_settings(
        SMS_BACKEND="twilio",
        TWILIO_ACCOUNT_SID="ACxxx",
        TWILIO_AUTH_TOKEN="tok",
        TWILIO_FROM_NUMBER="+15550001111",
    )
    def test_twilio_success(self):
        resp = MagicMock()
        resp.status = 201
        resp.__enter__ = lambda s: s
        resp.__exit__ = MagicMock(return_value=False)
        with patch("shifts.notify_channels.urllib.request.urlopen", return_value=resp):
            self.assertTrue(send_sms(to="+15551234567", body="ping"))

    @override_settings(
        SMS_BACKEND="twilio",
        TWILIO_ACCOUNT_SID="ACxxx",
        TWILIO_AUTH_TOKEN="tok",
        TWILIO_FROM_NUMBER="+15550001111",
    )
    def test_twilio_http_error(self):
        err = urllib.error.HTTPError(
            "https://api.twilio.com", 400, "bad", hdrs=None, fp=io.BytesIO(b"nope")
        )
        with patch("shifts.notify_channels.urllib.request.urlopen", side_effect=err):
            with self.assertRaises(NotifyChannelError):
                send_sms(to="+15551234567", body="ping")

    def test_web_push_empty_subscription(self):
        self.assertFalse(send_web_push(subscription={}, title="t", body="b"))
        self.assertFalse(send_web_push(subscription=None, title="t", body="b"))

    @override_settings(WEB_PUSH_VAPID_PRIVATE_KEY="")
    def test_web_push_fake_without_vapid(self):
        self.assertTrue(
            send_web_push(
                subscription={"endpoint": "https://push.example/x", "keys": {}},
                title="Alert",
                body="Body",
            )
        )

    @override_settings(WEB_PUSH_VAPID_PRIVATE_KEY="secret")
    def test_web_push_missing_pywebpush(self):
        import builtins

        real_import = builtins.__import__

        def fake_import(name, *args, **kwargs):
            if name == "pywebpush" or (isinstance(name, str) and name.startswith("pywebpush")):
                raise ImportError("missing")
            return real_import(name, *args, **kwargs)

        with patch("builtins.__import__", side_effect=fake_import):
            ok = send_web_push(
                subscription={
                    "endpoint": "https://push.example/x",
                    "keys": {"p256dh": "a", "auth": "b"},
                },
                title="t",
                body="b",
            )
            self.assertFalse(ok)

    @override_settings(WEB_PUSH_VAPID_PRIVATE_KEY="secret", WEB_PUSH_VAPID_SUBJECT="mailto:ops@x.com")
    def test_web_push_success_and_failure(self):
        mock_mod = MagicMock()
        mock_mod.webpush = MagicMock()
        with patch.dict("sys.modules", {"pywebpush": mock_mod}):
            self.assertTrue(
                send_web_push(
                    subscription={"endpoint": "https://push.example/x", "keys": {"p256dh": "a", "auth": "b"}},
                    title="t",
                    body="b",
                    url="/dash",
                )
            )
            mock_mod.webpush.assert_called_once()
            mock_mod.webpush.side_effect = RuntimeError("boom")
            self.assertFalse(
                send_web_push(
                    subscription={"endpoint": "https://push.example/y", "keys": {"p256dh": "a", "auth": "b"}},
                    title="t",
                    body="b",
                )
            )


class HttpLaborGatewayHelperTests(SimpleTestCase):
    def setUp(self):
        self.gw = _HttpLaborGateway()
        self.gw.provider = "test"

    def test_parse_dt_aware_naive_and_bad(self):
        aware = timezone.now()
        self.assertEqual(self.gw._parse_dt(aware), aware)
        naive = datetime(2026, 1, 2, 15, 0, 0)
        parsed = self.gw._parse_dt(naive)
        self.assertTrue(timezone.is_aware(parsed))
        iso = self.gw._parse_dt("2026-01-02T15:00:00Z")
        self.assertTrue(timezone.is_aware(iso))
        with self.assertRaises(LaborError):
            self.gw._parse_dt("not-a-date")
        with self.assertRaises(LaborError):
            self.gw._parse_dt(None)

    def test_get_json_success(self):
        payload = {"ok": True}
        resp = MagicMock()
        resp.read.return_value = json.dumps(payload).encode()
        resp.__enter__ = lambda s: s
        resp.__exit__ = MagicMock(return_value=False)
        with patch("shifts.labor.urllib.request.urlopen", return_value=resp):
            self.assertEqual(self.gw._get_json("https://example.com/x"), payload)

    def test_get_json_http_url_and_bad_json(self):
        err = urllib.error.HTTPError(
            "https://x", 401, "no", hdrs=None, fp=io.BytesIO(b"denied")
        )
        with patch("shifts.labor.urllib.request.urlopen", side_effect=err):
            with self.assertRaises(LaborError) as ctx:
                self.gw._get_json("https://example.com/x")
            self.assertIn("401", str(ctx.exception))

        with patch(
            "shifts.labor.urllib.request.urlopen",
            side_effect=urllib.error.URLError("down"),
        ):
            with self.assertRaises(LaborError):
                self.gw._get_json("https://example.com/x")

        resp = MagicMock()
        resp.read.return_value = b"not-json"
        resp.__enter__ = lambda s: s
        resp.__exit__ = MagicMock(return_value=False)
        with patch("shifts.labor.urllib.request.urlopen", return_value=resp):
            with self.assertRaises(LaborError):
                self.gw._get_json("https://example.com/x")


@override_settings(LABOR_USE_FAKE=False)
class RealLaborGatewayParseTests(TestCase):
    def setUp(self):
        self.t = Tenant("GwParse")
        self.start = timezone.now()
        self.end = self.start + timedelta(hours=8)

    def _slot_window(self):
        return dict(
            location=self.t.location,
            window_start=self.start,
            window_end=self.end,
        )

    def test_seven_shifts_parses_rows(self):
        gw = SevenShiftsGateway()
        data = {
            "data": [
                {
                    "id": 9,
                    "start": self.start.isoformat(),
                    "end": self.end.isoformat(),
                    "user": {"first_name": "Ada", "last_name": "Lovelace", "email": "a@x.com"},
                    "role": {"name": "Bar"},
                }
            ]
        }
        with patch.object(gw, "_get_json", return_value=data):
            slots = gw.fetch_on_duty(
                secrets={"api_key": "k"},
                config={"company_id": "c1", "location_id": "L1"},
                **self._slot_window(),
            )
        self.assertEqual(len(slots), 1)
        self.assertEqual(slots[0].employee_name, "Ada Lovelace")
        self.assertEqual(slots[0].role, "Bar")

    def test_seven_shifts_requires_creds(self):
        with self.assertRaises(LaborError):
            SevenShiftsGateway().fetch_on_duty(
                secrets={}, config={}, **self._slot_window()
            )

    def test_hotschedules_parses_and_uses_api_base(self):
        gw = HotSchedulesGateway()
        data = {
            "shifts": [
                {
                    "id": "hs1",
                    "employeeName": "Sam",
                    "email": "s@x.com",
                    "jobName": "Host",
                    "startTime": self.start.isoformat(),
                    "endTime": self.end.isoformat(),
                }
            ]
        }
        with patch.object(gw, "_get_json", return_value=data) as get:
            slots = gw.fetch_on_duty(
                secrets={"api_key": "k"},
                config={"store_id": "42", "api_base": "https://hs.example/api"},
                **self._slot_window(),
            )
        self.assertEqual(slots[0].employee_name, "Sam")
        self.assertTrue(get.call_args[0][0].startswith("https://hs.example/api/schedule"))

    def test_sling_and_wheniwork_parse(self):
        sling = SlingGateway()
        sling_data = [
            {
                "id": 1,
                "dtstart": self.start.isoformat(),
                "dtend": self.end.isoformat(),
                "user": {"name": "Jordan", "email": "j@x.com"},
                "position": {"name": "Server"},
            }
        ]
        with patch.object(sling, "_get_json", return_value=sling_data):
            slots = sling.fetch_on_duty(
                secrets={"api_key": "k"},
                config={"organization_id": "org"},
                **self._slot_window(),
            )
        self.assertEqual(slots[0].employee_name, "Jordan")

        wiw = WhenIWorkGateway()
        wiw_data = {
            "shifts": [
                {
                    "id": 3,
                    "user_id": 7,
                    "start_time": self.start.isoformat(),
                    "end_time": self.end.isoformat(),
                    "position_name": "Cook",
                }
            ],
            "users": [{"id": 7, "first_name": "Kim", "last_name": "Lee", "email": "k@x.com"}],
        }
        with patch.object(wiw, "_get_json", return_value=wiw_data):
            slots = wiw.fetch_on_duty(
                secrets={"access_token": "t"},
                config={"location_id": "9"},
                **self._slot_window(),
            )
        self.assertEqual(slots[0].employee_name, "Kim Lee")
        self.assertEqual(slots[0].role, "Cook")

    def test_get_labor_gateway_unknown(self):
        with self.assertRaises(LaborError):
            get_labor_gateway("deputy")

    def test_fake_gateway_and_catalog(self):
        slots = FakeLaborGateway().fetch_on_duty(
            location=self.t.location,
            secrets={},
            config={"demo_names": ["A", "B"], "demo_roles": ["R"]},
            window_start=self.start,
            window_end=self.end,
        )
        self.assertEqual(len(slots), 2)
        catalog = list_labor_providers()
        self.assertEqual(len(catalog), 4)
        self.assertIn("api_key", catalog[0]["required_secrets"])
