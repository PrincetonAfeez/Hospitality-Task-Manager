"""Bearer-token authentication backed by ApiToken.

The ApiToken model shipped with an issue()/matches() pair that nothing called:
the API accepted session cookies only, so the model was decorative. This binds
it to DRF and enforces the revocation and expiry that matches() deliberately
does not check.
"""
from __future__ import annotations

from django.utils.translation import gettext_lazy as _
from rest_framework import authentication, exceptions

from .models import ApiToken

AUTH_SCHEME = "Bearer"


def client_ip(request) -> str | None:
    from .client_ip import client_ip as _client_ip

    return _client_ip(request)


class ApiTokenAuthentication(authentication.BaseAuthentication):
    """Authenticate `Authorization: Bearer <prefix>.<secret>`.

    The prefix is a public, indexed lookup key; the secret is compared against a
    stored SHA-256 digest in constant time. A malformed, unknown, revoked or
    expired token is rejected with the same generic message so the header cannot
    be used to enumerate valid prefixes.
    """

    keyword = AUTH_SCHEME

    def authenticate_header(self, request) -> str:
        return self.keyword

    def authenticate(self, request):
        header = authentication.get_authorization_header(request).decode("latin-1")
        if not header:
            return None
        parts = header.split()
        if parts[0].lower() != self.keyword.lower():
            # Another authenticator (session) may handle this request.
            return None
        if len(parts) != 2:
            raise exceptions.AuthenticationFailed(_("Invalid token header."))

        raw = parts[1]
        prefix, _sep, secret = raw.partition(".")
        if not prefix or not secret:
            raise exceptions.AuthenticationFailed(_("Invalid token."))

        token = (
            ApiToken.objects.select_related("owner", "location", "organization")
            .filter(prefix=prefix)
            .first()
        )
        if token is None or not token.matches(secret):
            raise exceptions.AuthenticationFailed(_("Invalid token."))
        if not token.is_active:
            raise exceptions.AuthenticationFailed(_("Invalid token."))
        if not token.owner.is_active:
            raise exceptions.AuthenticationFailed(_("Invalid token."))
        # Fail closed when the owner no longer holds an active membership at
        # the token's location (offboard / rehire must mint a new token).
        from .policies import effective_tier

        if effective_tier(token.owner, token.location) is None:
            raise exceptions.AuthenticationFailed(_("Invalid token."))

        token.mark_used(ip=client_ip(request))
        # Downstream permission checks read request.auth to enforce scopes.
        return (token.owner, token)
