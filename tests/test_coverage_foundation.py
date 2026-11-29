"""High-density unit coverage for foundation modules."""
from __future__ import annotations

from datetime import datetime, time
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

from cryptography.fernet import Fernet
from django.core.exceptions import ImproperlyConfigured
from django.core.files.uploadhandler import StopUpload
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from rest_framework.exceptions import AuthenticationFailed

from shifts.authentication import ApiTokenAuthentication
from shifts.business_time import business_date_for
from shifts.client_ip import client_ip
from shifts.crypto import SecretDecryptionError, open_secrets, seal_secrets
from shifts.entitlement import (
    SubscriptionBlocked,
    entitled_locations,
    organization_is_blocking,
    require_entitlement,
    subscription_for,
)
from shifts.enums import ApiScope, CapabilityTier, SubscriptionStatus
from shifts.middleware import RequestIDLogFilter, RequestIDMiddleware, SecurityHeadersMiddleware
from shifts.models import Subscription
from shifts.pagination import TimestampCursorPagination
from shifts.ratelimit import rate_limit
from shifts.services import issue_api_token
from shifts.upload_handlers import (
    SizeLimitedMemoryFileUploadHandler,
    SizeLimitedTemporaryFileUploadHandler,
    _max_bytes,
)
from tests.factories import Tenant


class UploadHandlerTests(SimpleTestCase):
    @override_settings(EVIDENCE_MAX_BYTES=100)
    def test_max_bytes_includes_megabyte_buffer(self):
        self.assertEqual(_max_bytes(), 100 + 1024 * 1024)

    @override_settings(EVIDENCE_MAX_BYTES=50)
    def test_memory_handler_stops_oversized_chunk(self):
        handler = SizeLimitedMemoryFileUploadHandler()
        # Handler allows EVIDENCE_MAX_BYTES + 1MiB before StopUpload.
        with self.assertRaises(StopUpload):
            handler.receive_data_chunk(b"x" * (_max_bytes() + 1), start=0)

    @override_settings(EVIDENCE_MAX_BYTES=1000)
    def test_memory_handler_allows_small_chunk(self):
        handler = SizeLimitedMemoryFileUploadHandler()
        with patch.object(
            SizeLimitedMemoryFileUploadHandler.__bases__[0],
            "receive_data_chunk",
            return_value=b"ok",
        ) as parent:
            result = handler.receive_data_chunk(b"tiny", start=0)
        self.assertEqual(result, b"ok")
        parent.assert_called_once()

    @override_settings(EVIDENCE_MAX_BYTES=1000)
    def test_temporary_handler_allows_small_chunk(self):
        handler = SizeLimitedTemporaryFileUploadHandler()
        handler.activated = True
        handler.file = MagicMock()
        # Temporary handler writes via file; just ensure StopUpload not raised.
        with patch.object(
            SizeLimitedTemporaryFileUploadHandler.__bases__[0],
            "receive_data_chunk",
            return_value=b"ok",
        ) as parent:
            result = handler.receive_data_chunk(b"tiny", start=0)
        self.assertEqual(result, b"ok")
        parent.assert_called_once()

    @override_settings(EVIDENCE_MAX_BYTES=50)
    def test_temporary_handler_stops_oversized_chunk(self):
        handler = SizeLimitedTemporaryFileUploadHandler()
        with self.assertRaises(StopUpload):
            handler.receive_data_chunk(b"x" * (_max_bytes() + 1), start=0)


class EntitlementTests(TestCase):
    def setUp(self):
        self.t = Tenant("Entitle")
        self.user = self.t.member("u@entitle.com", CapabilityTier.STAFF)

    def test_no_subscription_never_blocks(self):
        self.assertIsNone(subscription_for(self.t.org))
        require_entitlement(self.t.org)
        self.assertFalse(organization_is_blocking(self.t.org))
        self.assertIn(self.t.location, entitled_locations(self.user))

    def test_canceled_subscription_blocks(self):
        Subscription.objects.create(
            organization=self.t.org,
            plan="pro",
            status=SubscriptionStatus.CANCELED,
            canceled_at=timezone.now(),
        )
        with self.assertRaises(SubscriptionBlocked) as ctx:
            require_entitlement(self.t.org)
        self.assertEqual(ctx.exception.organization, self.t.org)
        self.assertTrue(organization_is_blocking(self.t.org))
        self.assertNotIn(self.t.location.id, entitled_locations(self.user).values_list("id", flat=True))

    def test_active_subscription_allows(self):
        Subscription.objects.create(
            organization=self.t.org, plan="pro", status=SubscriptionStatus.ACTIVE
        )
        require_entitlement(self.t.org)
        self.assertFalse(organization_is_blocking(self.t.org))

    def test_subscription_for_none_org(self):
        self.assertIsNone(subscription_for(None))


class CryptoTests(TestCase):
    def test_seal_open_round_trip(self):
        sealed = seal_secrets({"signing_secret": "abc123"})
        self.assertIn("__fernet__", sealed)
        self.assertEqual(open_secrets(sealed)["signing_secret"], "abc123")

    def test_already_sealed_passthrough(self):
        sealed = seal_secrets({"a": "1"})
        again = seal_secrets(sealed)
        self.assertEqual(again, sealed)
        self.assertIs(again, sealed)

    def test_legacy_plaintext_passthrough(self):
        self.assertEqual(open_secrets({"plain": "x"}), {"plain": "x"})
        self.assertEqual(open_secrets(None), {})

    def test_bad_key_raises_improperly_configured(self):
        with override_settings(FIELD_ENCRYPTION_KEY="not-a-fernet-key"):
            with self.assertRaises(ImproperlyConfigured):
                seal_secrets({"x": "y"})

    def test_wrong_key_raises_decryption_error(self):
        sealed = seal_secrets({"k": "v"})
        other = Fernet.generate_key().decode()
        with override_settings(FIELD_ENCRYPTION_KEY=other):
            with self.assertRaises(SecretDecryptionError):
                open_secrets(sealed)


class BusinessTimeTests(TestCase):
    def setUp(self):
        self.t = Tenant("BizDate", tz="America/Los_Angeles")
        self.t.location.business_day_cutoff = time(4, 0)
        self.t.location.save(update_fields=["business_day_cutoff"])

    def test_before_cutoff_belongs_to_previous_day(self):
        moment = datetime(2026, 7, 20, 10, 0, tzinfo=ZoneInfo("UTC"))  # 3am LA
        self.assertEqual(
            business_date_for(moment, self.t.location).isoformat(), "2026-07-19"
        )

    def test_after_cutoff_is_local_calendar_day(self):
        moment = datetime(2026, 7, 20, 12, 0, tzinfo=ZoneInfo("UTC"))  # 5am LA
        self.assertEqual(
            business_date_for(moment, self.t.location).isoformat(), "2026-07-20"
        )


class ClientIpTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    @override_settings(NUM_PROXIES=0)
    def test_ignores_xff_when_no_proxies(self):
        req = self.factory.get("/", HTTP_X_FORWARDED_FOR="9.9.9.9")
        req.META["REMOTE_ADDR"] = "1.1.1.1"
        self.assertEqual(client_ip(req), "1.1.1.1")

    @override_settings(NUM_PROXIES=2)
    def test_uses_nth_from_right(self):
        req = self.factory.get("/", HTTP_X_FORWARDED_FOR="1.1.1.1, 2.2.2.2, 3.3.3.3")
        req.META["REMOTE_ADDR"] = "3.3.3.3"
        self.assertEqual(client_ip(req), "1.1.1.1")


class MiddlewareTests(SimpleTestCase):
    def test_request_id_minted_and_echoed(self):
        def view(request):
            from django.http import HttpResponse

            return HttpResponse("ok")

        mw = RequestIDMiddleware(view)
        req = RequestFactory().get("/")
        resp = mw(req)
        self.assertTrue(req.request_id)
        self.assertEqual(resp["X-Request-ID"], req.request_id)

    def test_inbound_request_id_honoured(self):
        def view(request):
            from django.http import HttpResponse

            return HttpResponse("ok")

        mw = RequestIDMiddleware(view)
        req = RequestFactory().get("/", HTTP_X_REQUEST_ID="abc123def456")
        resp = mw(req)
        self.assertEqual(resp["X-Request-ID"], "abc123def456")

    def test_log_filter_injects_request_id(self):
        import logging

        record = logging.LogRecord("n", logging.INFO, __file__, 1, "msg", (), None)
        self.assertTrue(RequestIDLogFilter().filter(record))
        self.assertTrue(hasattr(record, "request_id"))

    @override_settings(CONTENT_SECURITY_POLICY="default-src 'self'")
    def test_security_headers(self):
        def view(request):
            from django.http import HttpResponse

            return HttpResponse("ok")

        mw = SecurityHeadersMiddleware(view)
        resp = mw(RequestFactory().get("/"))
        self.assertEqual(resp["Content-Security-Policy"], "default-src 'self'")
        self.assertEqual(resp["Referrer-Policy"], "same-origin")
        self.assertEqual(resp["X-Content-Type-Options"], "nosniff")


class PaginationTests(SimpleTestCase):
    def test_cursor_pagination_config(self):
        paginator = TimestampCursorPagination()
        self.assertEqual(paginator.ordering, "-created_at")
        self.assertEqual(paginator.max_page_size, 200)
        self.assertEqual(paginator.page_size_query_param, "page_size")


class ApiTokenAuthTests(TestCase):
    def setUp(self):
        self.t = Tenant("TokAuth")
        self.owner = self.t.member("own@tok.com", CapabilityTier.OWNER)
        self.token, self.secret = issue_api_token(
            location=self.t.location,
            owner=self.owner,
            name="ci",
            scopes=[ApiScope.READ_TASKS],
            actor=self.owner,
        )
        self.auth = ApiTokenAuthentication()
        self.factory = RequestFactory()

    def test_authenticate_header(self):
        self.assertEqual(self.auth.authenticate_header(None), "Bearer")

    def test_missing_header_returns_none(self):
        self.assertIsNone(self.auth.authenticate(self.factory.get("/")))

    def test_wrong_scheme_returns_none(self):
        req = self.factory.get("/", HTTP_AUTHORIZATION="Basic abc")
        self.assertIsNone(self.auth.authenticate(req))

    def test_malformed_header(self):
        req = self.factory.get("/", HTTP_AUTHORIZATION="Bearer onlyonepart")
        with self.assertRaises(AuthenticationFailed):
            self.auth.authenticate(req)

    def test_valid_token(self):
        req = self.factory.get("/", HTTP_AUTHORIZATION=f"Bearer {self.secret}")
        user, auth = self.auth.authenticate(req)
        self.assertEqual(user, self.owner)
        self.assertEqual(auth.pk, self.token.pk)

    def test_revoked_token_rejected(self):
        self.token.revoke(actor=self.owner)
        self.token.save()
        req = self.factory.get("/", HTTP_AUTHORIZATION=f"Bearer {self.secret}")
        with self.assertRaises(AuthenticationFailed):
            self.auth.authenticate(req)

    def test_inactive_owner_rejected(self):
        self.owner.is_active = False
        self.owner.save(update_fields=["is_active"])
        req = self.factory.get("/", HTTP_AUTHORIZATION=f"Bearer {self.secret}")
        with self.assertRaises(AuthenticationFailed):
            self.auth.authenticate(req)


class RateLimitUnitTests(TestCase):
    @override_settings(RATELIMIT_ENABLE=True)
    def test_rate_limit_trips_after_limit(self):
        from django.http import HttpResponse

        @rate_limit("unit_scope", limit=2, window=3600, methods=("POST",))
        def view(request):
            return HttpResponse("ok")

        factory = RequestFactory()
        for _ in range(2):
            resp = view(factory.post("/"))
            self.assertEqual(resp.status_code, 200)
        resp = view(factory.post("/"))
        self.assertEqual(resp.status_code, 429)

    @override_settings(RATELIMIT_ENABLE=True)
    def test_get_not_counted(self):
        from django.http import HttpResponse

        @rate_limit("unit_get", limit=1, window=3600, methods=("POST",))
        def view(request):
            return HttpResponse("ok")

        factory = RequestFactory()
        self.assertEqual(view(factory.get("/")).status_code, 200)
        self.assertEqual(view(factory.get("/")).status_code, 200)

    @override_settings(RATELIMIT_ENABLE=True)
    def test_increment_is_add_then_incr_not_get(self):
        from shifts.ratelimit import _increment

        self.assertEqual(_increment("rl:unit_atomic:test", 3600), 1)
        self.assertEqual(_increment("rl:unit_atomic:test", 3600), 2)
        self.assertEqual(_increment("rl:unit_atomic:test", 3600), 3)
