"""Write a portable, gzipped JSON snapshot of application data (+ media).

DB-agnostic (uses ``dumpdata``, not ``pg_dump``), so it runs the same on SQLite
and PostgreSQL and produces a file that ``loaddata`` can restore. This is a
baseline safety net, not a replacement for provider-managed physical backups.

The snapshot includes ``auth.User`` rows -- i.e. password hashes and email
addresses -- so the output file is sensitive at rest. Write it to an access-
controlled location and encrypt it before moving it off-box.

When ``MEDIA_ROOT`` contains files, a sibling ``.media.tar.gz`` is written so
evidence/export blobs are restorable alongside the relational snapshot.
"""
from __future__ import annotations

import gzip
import os
import tarfile

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import BaseCommand
from django.utils import timezone


class Command(BaseCommand):
    help = "Write a gzipped JSON snapshot (and media tarball) to a backups directory."

    def add_arguments(self, parser):
        parser.add_argument("--output-dir", default="backups")

    def handle(self, *args, **options):
        out_dir = options["output_dir"]
        os.makedirs(out_dir, exist_ok=True)
        stamp = timezone.now().strftime("%Y%m%d-%H%M%S")
        path = os.path.join(out_dir, f"shiftos-{stamp}.json.gz")
        with gzip.open(path, "wt", encoding="utf-8") as handle:
            # Exclude the noisy, reconstructible tables; keep app data + accounts.
            call_command(
                "dumpdata", "shifts", "auth.User", "auth.Group",
                indent=2, stdout=handle,
            )
        self.stdout.write(self.style.SUCCESS(f"Backup written to {path}"))

        media_root = str(getattr(settings, "MEDIA_ROOT", "") or "")
        if media_root and os.path.isdir(media_root) and os.listdir(media_root):
            media_path = os.path.join(out_dir, f"shiftos-{stamp}.media.tar.gz")
            with tarfile.open(media_path, "w:gz") as archive:
                archive.add(media_root, arcname="media")
            self.stdout.write(self.style.SUCCESS(f"Media archive written to {media_path}"))
        else:
            self.stdout.write("No media files to archive.")
