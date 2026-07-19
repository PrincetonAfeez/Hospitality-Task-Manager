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
        cached = set(
            models.Membership.objects.filter(
                user=request.user, is_active=True, capability_tier__gte=CapabilityTier.OWNER
            ).values_list("location_id", flat=True)
        )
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
    models.NotificationPolicy,
    models.EscalationRule,
    models.EscalationOccurrence,
    models.ImportRun,
    models.ExportRun,
    models.TemplateImport,
    models.TemplateRolloutTarget,
    models.DataRetentionPolicy,
    models.OfflineReplayConflict,
]:
    admin.site.register(model, TenantScopedAdmin)

# Organization-scoped models (no location FK).
for model in [
    models.TemplateItem,
    models.ChecklistLibrary,
    models.LibraryTemplateVersion,
    models.Region,
    models.OrganizationMembership,
    models.TemplateRollout,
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
