# Security review — Shift OS

| Field | Value |
| --- | --- |
| Date | 2026-11-28 |
| Reviewer | Shift OS engineering |
| Scope | Static review of auth, tenancy, egress, export/erase, and integrations |
| Method | Code review against `audit_framework_saas.md` ENTERPRISE contract + remediation verification |
| Result | Pass for in-scope controls; residual items listed below |

## Surfaces reviewed

- Public web: signup/login/password-reset/invite-accept/billing webhook
- Authenticated HTMX dashboard, settings export/erase, integrations, region rollup
- Bearer `/api/v1/*` (labor, integrations, push-subscribe, analytics)
- Outbound: webhooks, labor HTTP, Web Push, optional Twilio/Anthropic/Stripe/Sentry

## Controls verified

1. **Tenant isolation** — `TenantScoped` + membership-gated selectors; cross-tenant tests in `tests/test_security_and_tenancy.py`.
2. **Secrets** — no committed tenant export dumps; `.env` / export artifacts gitignored; `FIELD_ENCRYPTION_KEY` required in production; integration secrets Fernet-sealed.
3. **Labor SSRF** — HotSchedules ignores tenant `api_base`; settings-only `HOTSCHEDULES_API_BASE`; `_request_bytes` validates public IP and does not follow redirects; upsert strips `api_base`.
4. **Webhook SSRF** — `validate_webhook_url` + IP-pinned delivery (`shifts/webhooks.py`); `upsert_integration` calls `full_clean()`.
5. **Web Push SSRF** — host allowlist (FCM/Mozilla/Apple/WNS); `validate_push_endpoint` at subscribe; send-time re-validation before `pywebpush`.
6. **GDPR portability** — `export_tenant` includes roster, notification prefs (SMS/push), push subscriptions, and region-member users.
7. **Fake adapters** — `LABOR_USE_FAKE` / billing fake blocked in production without explicit allow flags.
8. **Rollup cost** — web and API analytics rollups score-then-cap (`ROLLUP_SCORE_LIMIT` / `ROLLUP_RESULT_LIMIT`).
9. **Backup** — `manage.py backup`, DR runbook, CI backup smoke, dated `docs/RESTORE_DRILL.md`.

## Residual / out of scope

- Third-party penetration test engagement (recommended before large paid rollout; not a substitute for this review).
- Counsel sign-off on Terms/Privacy for each commercial jurisdiction.
- AV/malware scanning on uploads (accepted product limitation).
- SSO/SAML/SCIM/MFA (accepted product limitation).

## Sign-off

This document is the in-repo **security review evidence** for ENTERPRISE stage readiness of the controls above. It is not a paid external pen-test report.
