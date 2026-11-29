# Disaster recovery

## Targets

| Metric | Target | Notes |
| --- | --- | --- |
| RPO | ≤ 24 hours | Portable `manage.py backup` + media tarball on a daily schedule; tighten with provider PITR. |
| RTO | ≤ 4 hours | Restore DB + media onto a fresh app release; verify `/readyz` and one login. |

These are operational targets for a single-region deploy. Multi-region active-active
is out of scope.

## Backup inventory

1. **Provider physical backups** (PostgreSQL PITR / snapshots) — primary.
2. **`manage.py backup`** — gzipped `dumpdata` of `shifts` + `auth.User` /
   `auth.Group`, plus `*.media.tar.gz` when `MEDIA_ROOT` has files.
3. **Secrets** — held in the platform secret store (never in the backup tarball
   as plaintext env files).

Schedule the portable backup daily; encrypt the artifacts at rest; store off-box.

## Restore runbook (scratch environment first)

1. Provision empty PostgreSQL + Redis; set production env vars including
   `MEDIA_DURABLE=1` and a durable `MEDIA_ROOT`.
2. `python manage.py migrate --noinput`
3. `gunzip -c shiftos-YYYYMMDD-HHMMSS.json.gz \| python manage.py loaddata --format=json -`
4. `tar -xzf shiftos-YYYYMMDD-HHMMSS.media.tar.gz` into the host so `media/`
   lands on `MEDIA_ROOT` (adjust paths to match your layout).
5. `python manage.py check --deploy`
6. Start web + worker + beat; confirm `GET /readyz` → 200; log in as an owner;
   open one evidence file and one handoff.

Rehearse this on a scratch database at least once per quarter. An unrehearsed
backup is not a restore plan. CI runs a portable backup smoke on every push;
dated drill records live in `docs/RESTORE_DRILL.md`.

## Deploy rollback

- Prefer expand/contract schema changes.
- If a release includes a destructive migration, take a portable backup
  immediately before deploy.
- Rollback = redeploy the previous release artifact. Do **not** rely on
  reversing data-dropping migrations (`RunPython.noop` reverse is intentional);
  restore the pre-deploy backup instead when schema/data cannot roll forward-safe.
