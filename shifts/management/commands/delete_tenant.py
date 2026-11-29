"""Permanently delete one organization and all its data (GDPR/CCPA erasure).

Irreversible. Prompts for confirmation unless ``--yes`` is passed, and always
requires a ``--reason`` for the operational record.
"""
from __future__ import annotations

from django.core.management.base import BaseCommand, CommandError

from shifts.models import Organization
from shifts.services import delete_tenant


class Command(BaseCommand):
    help = "Permanently delete an organization and all of its data."

    def add_arguments(self, parser):
        parser.add_argument("organization_id", type=int)
        parser.add_argument("--reason", required=True, help="Why the data is being erased.")
        parser.add_argument("--yes", action="store_true", help="Skip the interactive confirmation.")
        parser.add_argument(
            "--keep-users", action="store_true",
            help="Do not delete users left with no other membership.",
        )
        parser.add_argument(
            "--skip-gateway",
            action="store_true",
            help="Do not cancel the payment-provider subscription (use with care).",
        )

    def handle(self, *args, **options):
        try:
            org = Organization.objects.get(pk=options["organization_id"])
        except Organization.DoesNotExist as exc:
            raise CommandError(f"No organization with id {options['organization_id']}.") from exc

        if not options["yes"]:
            confirm = input(
                f"Permanently delete '{org.name}' and ALL of its data? "
                f"Type the organization name to confirm: "
            )
            if confirm.strip() != org.name:
                self.stderr.write("Aborted -- name did not match.")
                return

        try:
            manifest = delete_tenant(
                org,
                reason=options["reason"],
                purge_orphan_users=not options["keep_users"],
                skip_gateway=options["skip_gateway"],
            )
        except Exception as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(self.style.SUCCESS(f"Tenant erased: {manifest}"))
