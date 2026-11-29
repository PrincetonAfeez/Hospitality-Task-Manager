"""drf-spectacular extensions so the OpenAPI schema matches runtime auth."""
from __future__ import annotations

from drf_spectacular.extensions import OpenApiAuthenticationExtension


class ApiTokenAuthenticationScheme(OpenApiAuthenticationExtension):
    """Document ``Authorization: Bearer <prefix>.<secret>`` for ApiTokenAuthentication."""

    target_class = "shifts.authentication.ApiTokenAuthentication"
    name = "bearerAuth"

    def get_security_definition(self, auto_schema):
        return {
            "type": "http",
            "scheme": "bearer",
            "bearerFormat": "prefix.secret",
            "description": (
                "Location-bound API token. Issue via the app; secret is shown once. "
                "Format: `<prefix>.<secret>`."
            ),
        }
