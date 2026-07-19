"""Scheduled and queued background work."""
from __future__ import annotations

import logging

from celery import shared_task
from django.conf import settings
from django.core.mail import EmailMessage
from django.db import transaction

from .enums import ACTIVE_SHIFT_STATES, DispatchChannel, RunState
from .models import DataRetentionPolicy, HandoffDispatch, Shift
from .services import (
    apply_retention_policy,
    drain_outbox as drain_outbox_service,
    expand_recurring_rules as expand_recurring_rules_service,
    locked,
    materialize_shift_tasks,
    sweep_escalations as sweep_escalations_service,
    sweep_overdue_tasks,
)

logger = logging.getLogger(__name__)


@shared_task
def sweep_overdue():
    return {"swept": sweep_overdue_tasks()}


@shared_task
def materialize_upcoming():
    shifts = Shift.objects.filter(state__in=ACTIVE_SHIFT_STATES).select_related(
        "template", "location"
    )
    created = 0
    for shift in shifts:
        created += materialize_shift_tasks(shift)
    return {"created": created}


@shared_task
def expand_recurring_rules():
    """Create Shift rows from RecurringRules; nothing else ever did."""
    return {"created": expand_recurring_rules_service()}


@shared_task
def drain_outbox():
    return drain_outbox_service()


@shared_task
def sweep_escalations():
    return {"fired": sweep_escalations_service()}


@shared_task(bind=True, max_retries=2)
def run_template_rollout(self, rollout_id: int):
    """Apply a queued template rollout across its target locations."""
    from .models import TemplateRollout
    from .services import execute_rollout

    rollout = TemplateRollout.objects.select_related("source_version").filter(pk=rollout_id).first()
    if rollout is None:
        return {"missing": rollout_id}
    execute_rollout(rollout)
    return {
        "rollout": rollout_id,
        "applied": rollout.applied,
        "diverged": rollout.diverged,
        "failed": rollout.failed,
    }


@shared_task(bind=True, max_retries=3)
def build_export(self, export_run_id: int):
    """Render a queued export off the request path."""
    from .models import ExportRun
    from .services import generate_export

    run = ExportRun.objects.select_related("location").filter(pk=export_run_id).first()
    if run is None:
        return {"missing": export_run_id}
    if run.status in (RunState.SUCCEEDED, RunState.RUNNING):
        return {"already_handled": export_run_id, "status": run.status}
    try:
        generate_export(run)
    except Exception as exc:  # noqa: BLE001
        logger.exception("Export %s failed", export_run_id)
        raise self.retry(exc=exc, countdown=min(2**self.request.retries * 10, 300))
    return {"exported": export_run_id, "rows": run.row_count}


@shared_task
def apply_retention_policies():
    results = {}
    for policy in DataRetentionPolicy.objects.select_related("location", "organization"):
        try:
            results[str(policy.pk)] = apply_retention_policy(policy)
        except Exception:  # noqa: BLE001 - one tenant must not stop the rest
            logger.exception("Retention failed for policy %s", policy.pk)
    return results


@shared_task(bind=True, max_retries=5)
def dispatch_handoff(self, dispatch_id: int):
    """Deliver a frozen handoff packet. Never enqueued before this existed."""
    with transaction.atomic():
        dispatch = (
            locked(HandoffDispatch.objects.filter(pk=dispatch_id))
            .select_related("packet", "location")
            .first()
        )
        if dispatch is None:
            return {"missing": dispatch_id}
        if dispatch.dispatched_at:
            return {"already_dispatched": dispatch_id}
        if dispatch.status == RunState.FAILED:
            return {"exhausted": dispatch_id}
        dispatch.status = RunState.RUNNING
        dispatch.save(update_fields=["status", "updated_at"])

    try:
        response = _deliver(dispatch)
    except Exception as exc:  # noqa: BLE001
        dispatch.mark_failed(str(exc))
        dispatch.save(update_fields=["status", "retry_count", "last_error", "updated_at"])
        if dispatch.status == RunState.PENDING:
            raise self.retry(exc=exc, countdown=min(2**dispatch.retry_count, 600))
        logger.error("Handoff dispatch %s exhausted retries", dispatch_id)
        return {"failed": dispatch_id}

    dispatch.mark_sent(response)
    dispatch.save(
        update_fields=["status", "dispatched_at", "provider_response", "last_error", "updated_at"]
    )
    return {"dispatched": dispatch_id}


def _deliver(dispatch: HandoffDispatch) -> dict:
    packet = dispatch.packet
    snapshot = packet.snapshot
    if dispatch.channel == DispatchChannel.EMAIL:
        body = _render_handoff_email(snapshot)
        message = EmailMessage(
            subject=f"Shift handoff - {snapshot.get('business_date')}",
            body=body,
            from_email=settings.DEFAULT_FROM_EMAIL,
            to=[dispatch.recipient],
        )
        sent = message.send(fail_silently=False)
        return {"provider": "email", "sent": sent}
    if dispatch.channel == DispatchChannel.WEBHOOK:
        # Transport intentionally not implemented in-process; a deployment
        # points this at its own egress worker.
        logger.info("Webhook handoff %s -> %s", dispatch.pk, dispatch.recipient)
        return {"provider": "webhook", "queued": True}
    raise ValueError(f"Unsupported dispatch channel: {dispatch.channel}")


def _render_handoff_email(snapshot: dict) -> str:
    lines = [f"Handoff for {snapshot.get('business_date')}", ""]
    blockers = snapshot.get("outstanding_blockers") or []
    if blockers:
        lines.append("Outstanding blocking work:")
        lines += [f"  - [{b['phase']}] {b['title']} ({b['state']})" for b in blockers]
        lines.append("")
    carry = snapshot.get("carry_forward") or []
    if carry:
        lines.append("Carry-forward notes:")
        lines += [f"  - {c['body']}" for c in carry]
        lines.append("")
    active_86 = snapshot.get("active_86") or []
    if active_86:
        lines.append("86 board:")
        lines += [f"  - {i['item_name']} ({i['state']})" for i in active_86]
        lines.append("")
    incidents = snapshot.get("incidents") or []
    if incidents:
        lines.append("Open incidents:")
        lines += [f"  - {i['summary']}" for i in incidents]
    return "\n".join(lines)
