# Service level objectives

Single-region Shift OS deploy targets (operational, not contractual SLA):

| SLO | Target | Measurement |
| --- | --- | --- |
| Availability | 99.5% monthly | Successful `GET /readyz` from uptime probe |
| API p95 latency | &lt; 800 ms | Authenticated `/api/v1/` read endpoints excluding exports |
| Dashboard p95 | &lt; 1.5 s TTFB | HTMX dashboard HTML for a typical location |
| Job freshness | Handoff / digest tasks start within 5 minutes of schedule | Celery beat + worker lag |
| RPO / RTO | ≤ 24 h / ≤ 4 h | See `docs/DISASTER_RECOVERY.md` |

Load testing is not productized in-repo; validate against these targets before a significant traffic increase.
