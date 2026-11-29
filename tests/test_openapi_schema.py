"""OpenAPI schema completeness for analytics + offline replay + Bearer auth."""
from __future__ import annotations

from django.test import TestCase
from drf_spectacular.validation import validate_schema
from rest_framework.test import APIClient

from shifts.enums import CapabilityTier
from tests.factories import Tenant


class OpenAPISchemaTests(TestCase):
    def setUp(self):
        self.t = Tenant("Schema Co")
        self.owner = self.t.member("owner@schema.com", CapabilityTier.OWNER)
        self.client = APIClient()
        self.client.force_authenticate(user=self.owner)

    def test_schema_documents_bearer_and_annotated_endpoints(self):
        response = self.client.get("/api/v1/schema/?format=json")
        self.assertEqual(response.status_code, 200)
        schema = response.json()
        validate_schema(schema)

        schemes = schema.get("components", {}).get("securitySchemes", {})
        self.assertIn("bearerAuth", schemes)
        self.assertEqual(schemes["bearerAuth"].get("scheme"), "bearer")

        paths = schema.get("paths", {})
        self.assertIn("/api/v1/analytics/", paths)
        self.assertIn("/api/v1/offline/replay/", paths)
        self.assertIn("/api/v1/labor/", paths)
        self.assertIn("/api/v1/labor/on-duty/", paths)
        self.assertIn("/api/v1/labor/sync/", paths)
        self.assertIn("/api/v1/integrations/", paths)
        analytics_get = paths["/api/v1/analytics/"]["get"]
        self.assertIn("200", analytics_get.get("responses", {}))
        replay_post = paths["/api/v1/offline/replay/"]["post"]
        self.assertIn("requestBody", replay_post)
        self.assertIn("200", replay_post.get("responses", {}))
