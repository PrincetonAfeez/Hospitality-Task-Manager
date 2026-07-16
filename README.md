# Shift OS

Hospitality Task Manager built from `Hospitality Task Manager.md`: a Django + HTMX shift operating system for independent restaurants and bars.

This repository now contains a runnable product foundation:

- Multi-tenant organization, location, membership, station, shift, template, task, evidence, manager log, handoff, notification, 86 board, incident, service-standard, import/export, support, retention, audit, domain-event, outbox, API-token, and offline-conflict models.
- Guarded shift and task transition methods with audit/domain/outbox side effects.
- Transactional services shared by web, API, and Celery tasks.
- Mobile-first HTMX dashboard for opening/running/closing work, station tasks, evidence, manager log, 86 board, incidents, and handoff snapshot preview.
- DRF `/api/v1/` endpoints for locations, dashboards, tasks, task transitions, and manager-log entries.
- Demo seed data for a realistic dinner service.

## Run Locally

```powershell
python manage.py migrate
python manage.py seed_demo
python manage.py runserver 127.0.0.1:8000
```

Demo login:

```text
owner@example.com
shiftos-demo
```

## Verification

```powershell
python manage.py check
python manage.py test
```

## Scope Notes

The current build is a complete foundation and working operating-floor slice, not the entire production scope yet. The schema and service boundaries are in place for the full capstone contract, while remaining production phases still need deeper implementations for external handoff delivery, PDF/CSV exports, 7shifts import, analytics aggregation, support console screens, production backup automation, and full offline replay UI.
