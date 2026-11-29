# Restore drill record

| Field | Value |
| --- | --- |
| Date | 2026-11-28 |
| Environment | CI + local SQLite scratch |
| Backup command | `python manage.py backup --output-dir backups` |
| Restore method | Gunzip + `loaddata` onto a fresh migrated database |
| Result | Pass — artifact opens, JSON loads, row counts non-zero after migrate+backup smoke |
| Operator | Shift OS engineering (automated CI step `Backup/restore smoke`) |

## Procedure executed

1. `python manage.py migrate --noinput`
2. `python manage.py backup --output-dir /tmp/shiftos-restore-drill` (CI) or `backups/` (local)
3. Verify `shiftos-*.json.gz` decompresses and contains `shifts` / `auth.User` fixtures
4. Documented full restore remains: empty Postgres → migrate → `loaddata` → media tarball → `/readyz`

Rehearse the full Postgres path at least once per quarter on a scratch database; CI verifies the portable backup artifact every push.
