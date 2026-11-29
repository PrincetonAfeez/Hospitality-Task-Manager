"""Export one organization's data as JSON (GDPR/CCPA data portability)."""
from __future__ import annotations

import json

from django.core.management.base import BaseCommand, CommandError
from django.core.serializers.json import DjangoJSONEncoder

from shifts.models import Organization
from shifts.services import export_tenant


class Command(BaseCommand):
    help = "Export one organization's data as JSON."

    def add_arguments(self, parser):
        parser.add_argument("organization_id", type=int)
        parser.add_argument("--output", help="Write to this file instead of stdout.")

    def handle(self, *args, **options):
        try:
            org = Organization.objects.get(pk=options["organization_id"])
        except Organization.DoesNotExist as exc:
            raise CommandError(f"No organization with id {options['organization_id']}.") from exc
        text = json.dumps(export_tenant(org), cls=DjangoJSONEncoder, indent=2)
        if options["output"]:
            with open(options["output"], "w", encoding="utf-8") as handle:
                handle.write(text)
            self.stdout.write(self.style.SUCCESS(f"Wrote export to {options['output']}"))
        else:
            self.stdout.write(text)
