# Incident response

## Ownership

| Severity | Who | First response target |
| --- | --- | --- |
| SEV-1 (data exposure, auth bypass, total outage) | On-call engineer + owner | 15 minutes |
| SEV-2 (billing/webhook/job fleet degraded) | On-call engineer | 1 hour |
| SEV-3 (single-tenant defect, non-blocking) | Next business day | — |

Set `OPS_ALERT_EMAIL` to the inbox that receives GDPR erasure requests and
operational alerts. Page that inbox (or your pager) when `/readyz` fails for
more than two consecutive probes.

## Signals

- **Liveness:** `GET /healthz` (dependency-free).
- **Readiness:** `GET /readyz` (database round-trip). Wire your load balancer /
  uptime monitor here; stop routing on sustained 503.
- **Errors:** Sentry when `SENTRY_DSN` is set (`requirements-observability.txt`).
- **Correlation:** every log line and response carries `X-Request-ID`.

## Status communications

1. Acknowledge in the ops channel within the SEV target.
2. Post a short external status note to customers if SEV-1/2 affects the floor
   (email owners via `OPS_ALERT_EMAIL` distribution, or your status page).
3. After mitigation, write a brief postmortem (trigger, blast radius, fix,
   follow-up) in the ops repo or ticket.

## Containment cheatsheet

- Rotate `SECRET_KEY` / `FIELD_ENCRYPTION_KEY` / `BILLING_WEBHOOK_SECRET` /
  API tokens only after confirming the exposure window.
- Disable a compromised integration by setting its status off; webhook delivery
  refuses unsigned integrations.
- Freeze billing changes by setting `BILLING_GATEWAY` read-only path (cancel
  Stripe subscription in the dashboard if local cancel cannot reach the gateway).
