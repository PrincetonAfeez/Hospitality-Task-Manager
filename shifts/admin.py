"""Admin, scoped to the tenants the operator actually belongs to.

Every model was previously registered with a bare ModelAdmin, so any user with
is_staff could read and edit every organization's data, and the append-only
event logs were fully editable and deletable through the UI.
"""
import logging

from django.contrib import admin
from django.contrib.auth import get_user_model

from . import models
from .enums import CapabilityTier
from .models import AppendOnlyViolation

logger = logging.getLogger(__name__)


def _owned_location_ids(request):
    """Location ids this operator may see, or None for unrestricted.

    Memoised on the request: this is consulted once per relation field per form
    render, which was re-running the same membership query half a dozen times
    to build a single page.
    """
    if request.user.is_superuser:
        return None
    cached = getattr(request, "_owned_location_ids", None)
    if cached is None:
        from .policies import accessible_locations, effective_tier

        owned = set()
        for location in accessible_locations(request.user):
            tier = effective_tier(request.user, location)
            if tier is not None and tier >= CapabilityTier.OWNER:
                owned.add(location.pk)
        cached = owned
        request._owned_location_ids = cached
    return cached


def _owned_organization_ids(request):
    allowed = _owned_location_ids(request)
    if allowed is None:
        return None
    cached = getattr(request, "_owned_organization_ids", None)
    if cached is None:
        cached = set(
            models.Location.objects.filter(id__in=allowed).values_list("organization_id", flat=True)
        )
        request._owned_organization_ids = cached
    return cached


def _visible_user_ids(request):
    """Users an operator may see: those already working somewhere they own.

    The user model is not tenant-scoped, so the generic relation scoping had no
    field to filter on and silently offered every user in the installation --
    letting an operator enumerate, and grant membership to, another tenant's
    staff.
    """
    allowed = _owned_location_ids(request)
    if allowed is None:
        return None
    return set(
        models.Membership.objects.filter(location_id__in=allowed).values_list("user_id", flat=True)
    ) | {request.user.pk}


class TenantRelationScopingMixin:
    """Scope related-object choices, not just the changelist.

    get_queryset() only filters the *list* view. Without this, the add/change
    form's FK and M2M widgets still offered every tenant's rows, so an operator
    could create records against a location they do not belong to -- the same
    cross-tenant hole the changelist filter was meant to close.
    """

    def _scope_related_queryset(self, db_field, request, queryset):
        allowed = _owned_location_ids(request)
        if allowed is None:
            return queryset
        model = db_field.remote_field.model
        if model is models.Location:
            return queryset.filter(id__in=allowed)
        if model is models.Organization:
            return queryset.filter(id__in=_owned_organization_ids(request))
        if model is get_user_model():
            return queryset.filter(id__in=_visible_user_ids(request))
        field_names = {f.name for f in model._meta.get_fields()}
        if "location" in field_names:
            return queryset.filter(location_id__in=allowed)
        if "organization" in field_names:
            return queryset.filter(organization_id__in=_owned_organization_ids(request))
        # An unrecognised relation must not be offered wholesale: fail closed
        # rather than leak whatever model this turns out to be.
        logger.warning(
            "Unscoped admin relation %s.%s -> %s; refusing to offer choices.",
            db_field.model.__name__, db_field.name, model.__name__,
        )
        return queryset.none()

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        formfield = super().formfield_for_foreignkey(db_field, request, **kwargs)
        if formfield is not None and hasattr(formfield, "queryset"):
            formfield.queryset = self._scope_related_queryset(
                db_field, request, formfield.queryset
            )
        return formfield

    def formfield_for_manytomany(self, db_field, request, **kwargs):
        formfield = super().formfield_for_manytomany(db_field, request, **kwargs)
        if formfield is not None and hasattr(formfield, "queryset"):
            formfield.queryset = self._scope_related_queryset(
                db_field, request, formfield.queryset
            )
        return formfield


class TenantScopedAdmin(TenantRelationScopingMixin, admin.ModelAdmin):
    """Restrict rows to locations the operator owns."""

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        allowed = _owned_location_ids(request)
        if allowed is None:
            return qs
        return qs.filter(location_id__in=allowed)


class OrganizationScopedAdmin(TenantRelationScopingMixin, admin.ModelAdmin):
    """For models scoped by organization rather than by location."""

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        allowed = _owned_organization_ids(request)
        if allowed is None:
            return qs
        return qs.filter(organization_id__in=allowed)


class ReadOnlyTenantAdmin(TenantScopedAdmin):
    """Event logs: visible, never mutable from the admin."""

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(models.Subscription)
class SubscriptionAdmin(TenantRelationScopingMixin, admin.ModelAdmin):
    list_display = ("organization", "plan", "status", "trial_ends_at", "current_period_end")
    list_filter = ("status", "plan")
    readonly_fields = ("gateway_customer_id", "gateway_subscription_id")

    def get_readonly_fields(self, request, obj=None):
        fields = list(super().get_readonly_fields(request, obj))
        # Organization is immutable once set; only superuser may choose it on add.
        if obj is not None or not request.user.is_superuser:
            fields.append("organization")
        if not request.user.is_superuser:
            # Status/period must come from the payment gateway, not staff UI.
            fields.extend(
                [
                    "status",
                    "plan",
                    "trial_ends_at",
                    "current_period_end",
                    "canceled_at",
                    "card_brand",
                    "card_last4",
                ]
            )
        return list(dict.fromkeys(fields))

    def has_add_permission(self, request):
        # Soft paywall: no Subscription row ⇒ never blocked. Creating rows is
        # superuser-only so staff cannot mint infinite trials.
        return request.user.is_superuser

    def has_delete_permission(self, request, obj=None):
        # Deleting the row would ungating the tenant forever.
        return request.user.is_superuser

    def save_model(self, request, obj, form, change):
        from .enums import SubscriptionStatus

        if obj.status == SubscriptionStatus.TRIALING and obj.trial_ends_at is None:
            from django.core.exceptions import ValidationError

            raise ValidationError("Trialing subscriptions require trial_ends_at.")
        super().save_model(request, obj, form, change)

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        allowed = _owned_organization_ids(request)
        if allowed is None:
            return qs
        return qs.filter(organization_id__in=allowed)


@admin.register(models.Plan)
class PlanAdmin(admin.ModelAdmin):
    list_display = ("name", "code", "base_price_cents", "per_seat_cents", "included_seats", "is_active")
    list_filter = ("is_active",)
    prepopulated_fields = {"code": ("name",)}

    def has_module_permission(self, request):
        return request.user.is_superuser

    def has_view_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_add_permission(self, request):
        return request.user.is_superuser

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_delete_permission(self, request, obj=None):
        return request.user.is_superuser


@admin.register(models.Invoice)
class InvoiceAdmin(TenantRelationScopingMixin, admin.ModelAdmin):
    list_display = ("created_at", "organization", "amount_display", "seats", "status", "attempts")
    list_filter = ("status",)
    readonly_fields = ("organization", "subscription", "period_start", "period_end", "seats", "amount_cents")

    def get_readonly_fields(self, request, obj=None):
        fields = list(super().get_readonly_fields(request, obj))
        if not request.user.is_superuser:
            fields.extend(["status", "attempts", "paid_at", "plan_code"])
        return list(dict.fromkeys(fields))

    def has_add_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return request.user.is_superuser

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        allowed = _owned_organization_ids(request)
        if allowed is None:
            return qs
        return qs.filter(organization_id__in=allowed)


@admin.register(models.Payment)
class PaymentAdmin(admin.ModelAdmin):
    list_display = ("created_at", "invoice", "amount_cents", "succeeded", "card_brand", "card_last4")
    list_filter = ("succeeded",)
    readonly_fields = (
        "invoice",
        "amount_cents",
        "succeeded",
        "card_brand",
        "card_last4",
        "failure_reason",
    )

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return request.user.is_superuser

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        allowed = _owned_organization_ids(request)
        if allowed is None:
            return qs
        return qs.filter(invoice__organization_id__in=allowed)


@admin.register(models.BillingEvent)
class BillingEventAdmin(TenantRelationScopingMixin, admin.ModelAdmin):
    list_display = ("created_at", "event_type", "organization", "processed")
    list_filter = ("event_type", "processed")
    readonly_fields = (
        "payload",
        "organization",
        "gateway_event_id",
        "event_type",
        "processed",
    )

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_delete_permission(self, request, obj=None):
        return request.user.is_superuser

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        allowed = _owned_organization_ids(request)
        if allowed is None:
            return qs
        return qs.filter(organization_id__in=allowed)


@admin.register(models.NotificationPreference)
class NotificationPreferenceAdmin(admin.ModelAdmin):
    list_display = (
        "user",
        "daily_digest",
        "email_immediate",
        "sms_immediate",
        "push_immediate",
        "updated_at",
    )
    list_filter = ("daily_digest", "email_immediate", "sms_immediate", "push_immediate")
    search_fields = ("user__username", "user__email", "phone_number")

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if request.user.is_superuser:
            return qs
        visible = _visible_user_ids(request)
        if visible is None:
            return qs
        return qs.filter(user_id__in=visible)


@admin.register(models.Organization)
class OrganizationAdmin(TenantRelationScopingMixin, admin.ModelAdmin):
    list_display = ("name", "is_active", "created_at")
    list_filter = ("is_active",)
    search_fields = ("name", "billing_reference")

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        allowed = _owned_organization_ids(request)
        if allowed is None:
            return qs
        return qs.filter(id__in=allowed)


@admin.register(models.Location)
class LocationAdmin(TenantRelationScopingMixin, admin.ModelAdmin):
    list_display = ("name", "organization", "timezone", "is_active")
    list_filter = ("is_active", "timezone")
    search_fields = ("name",)

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        allowed = _owned_location_ids(request)
        if allowed is None:
            return qs
        return qs.filter(id__in=allowed)


@admin.register(models.Shift)
class ShiftAdmin(TenantScopedAdmin):
    list_display = ("business_date", "location", "kind", "state", "manager")
    list_filter = ("state", "kind")
    date_hierarchy = "business_date"
    raw_id_fields = ("manager", "template")


@admin.register(models.TaskInstance)
class TaskInstanceAdmin(TenantScopedAdmin):
    list_display = ("title", "location", "phase", "state", "due_at", "blocks_phase_exit")
    list_filter = ("state", "phase", "blocks_phase_exit", "requires_verification")
    search_fields = ("title",)
    raw_id_fields = ("shift", "template_item", "assignee", "completed_by", "verified_by")


@admin.register(models.EvidenceArtifact)
class EvidenceArtifactAdmin(TenantScopedAdmin):
    list_display = ("kind", "status", "location", "received_at", "captured_offline")
    list_filter = ("kind", "status", "captured_offline")
    raw_id_fields = ("task", "log_entry", "created_by")


@admin.register(models.ApiToken)
class ApiTokenAdmin(TenantScopedAdmin):
    list_display = ("name", "location", "prefix", "is_active", "last_used_at", "expires_at")
    # The digest must never be editable, and there is no plaintext to show.
    readonly_fields = ("secret_hash", "prefix", "last_used_at", "last_used_ip")
    raw_id_fields = ("owner",)


@admin.register(models.AuditEvent)
class AuditEventAdmin(ReadOnlyTenantAdmin):
    list_display = ("created_at", "verb", "actor", "target_type", "target_id", "location")
    list_filter = ("verb",)
    search_fields = ("target_id", "target_type")
    date_hierarchy = "created_at"

    def delete_queryset(self, request, queryset):
        raise AppendOnlyViolation("AuditEvent is append-only.")


@admin.register(models.DomainEvent)
class DomainEventAdmin(ReadOnlyTenantAdmin):
    list_display = ("created_at", "event_type", "target_type", "target_id", "location")
    list_filter = ("event_type",)


@admin.register(models.OutboxEvent)
class OutboxEventAdmin(OrganizationScopedAdmin):
    list_display = ("created_at", "event_type", "state", "attempts", "next_attempt_at")
    list_filter = ("state", "event_type")
    readonly_fields = ("payload",)

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(models.IntegrationConnection)
class IntegrationConnectionAdmin(TenantScopedAdmin):
    list_display = ("provider", "location", "status", "last_synced_at")
    list_filter = ("status", "provider")
    # Secrets are never rendered into an editable form.
    exclude = ("encrypted_secrets",)


@admin.register(models.RosterAssignment)
class RosterAssignmentAdmin(TenantScopedAdmin):
    list_display = ("employee_name", "role", "provider", "location", "starts_at", "ends_at")
    list_filter = ("provider",)
    search_fields = ("employee_name", "employee_email", "external_id")


@admin.register(models.PushSubscription)
class PushSubscriptionAdmin(admin.ModelAdmin):
    list_display = ("user", "endpoint", "created_at")
    search_fields = ("user__username", "endpoint")
    readonly_fields = ("endpoint", "p256dh", "auth", "user_agent", "created_at", "updated_at")


@admin.register(models.SupportAction)
class SupportActionAdmin(ReadOnlyTenantAdmin):
    list_display = ("created_at", "action", "actor", "location")
    search_fields = ("action", "reason")


# Location-scoped models that need no bespoke configuration.
for model in [
    models.Station,
    models.Membership,
    models.ShiftTemplate,
    models.ChecklistTemplate,
    models.RecurringRule,
    models.ManagerLogEntry,
    models.EightySixItem,
    models.AvailabilityEvent,
    models.Incident,
    models.GuestRecoveryAction,
    models.CorrectiveAction,
    models.ServiceStandard,
    models.TimingCheck,
    models.StandardMiss,
    models.HandoffPacket,
    models.HandoffDispatch,
    models.Notification,
    models.Invitation,
    models.EscalationRule,
    models.EscalationOccurrence,
    models.ImportRun,
    models.ExportRun,
    models.TemplateImport,
    models.TemplateRolloutTarget,
    models.OfflineReplayConflict,
]:
    admin.site.register(model, TenantScopedAdmin)


@admin.register(models.DataRetentionPolicy)
class DataRetentionPolicyAdmin(TenantScopedAdmin):
    """Retention windows are compliance-critical — superuser-only edits."""

    list_display = (
        "location",
        "evidence_days",
        "temperature_log_days",
        "manager_log_days",
        "audit_days",
        "exports_days",
        "last_applied_at",
    )

    def has_add_permission(self, request):
        return request.user.is_superuser

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_delete_permission(self, request, obj=None):
        return request.user.is_superuser

# Organization-scoped models (no location FK).
for model in [
    models.TemplateItem,
    models.ChecklistLibrary,
    models.LibraryTemplateVersion,
    models.Region,
    models.OrganizationMembership,
    models.TemplateRollout,
    models.TrainingResource,
    models.CertificationType,
    models.Certification,
]:
    admin.site.register(model, OrganizationScopedAdmin)


@admin.register(models.RegionMembership)
class RegionMembershipAdmin(TenantRelationScopingMixin, admin.ModelAdmin):
    """Scoped through the region's organization -- it has no direct org field."""

    list_display = ("user", "region", "capability_tier", "is_active")
    list_filter = ("is_active", "capability_tier")
    raw_id_fields = ("user",)

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        allowed = _owned_organization_ids(request)
        if allowed is None:
            return qs
        return qs.filter(region__organization_id__in=allowed)
