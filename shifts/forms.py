from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError

from .industry_packs import pack_choices
from .labor import LABOR_PROVIDERS, PROVIDER_LABELS
from .models import (
    CorrectiveAction,
    EightySixItem,
    EvidenceArtifact,
    Incident,
    ManagerLogEntry,
    NotificationPreference,
)

#: A short, curated timezone list for self-serve signup (independent US venues).
SIGNUP_TIMEZONES = [
    ("America/New_York", "Eastern"),
    ("America/Chicago", "Central"),
    ("America/Denver", "Mountain"),
    ("America/Phoenix", "Arizona"),
    ("America/Los_Angeles", "Pacific"),
    ("America/Anchorage", "Alaska"),
    ("Pacific/Honolulu", "Hawaii"),
]


class SignupForm(forms.Form):
    """Public self-serve signup for a single independent restaurant."""

    restaurant_name = forms.CharField(
        max_length=200,
        widget=forms.TextInput(attrs={"class": "field", "placeholder": "Restaurant name"}),
    )
    owner_name = forms.CharField(
        max_length=150, required=False,
        widget=forms.TextInput(attrs={"class": "field", "placeholder": "Your name (optional)"}),
    )
    email = forms.EmailField(
        widget=forms.EmailInput(attrs={"class": "field", "placeholder": "you@restaurant.com"}),
    )
    password = forms.CharField(
        widget=forms.PasswordInput(attrs={"class": "field", "placeholder": "Password"}),
    )
    timezone_name = forms.ChoiceField(
        choices=SIGNUP_TIMEZONES, initial="America/Los_Angeles",
        widget=forms.Select(attrs={"class": "field"}),
    )
    industry_pack = forms.ChoiceField(
        choices=pack_choices(),
        initial="full_service",
        required=False,
        label="Venue type",
        help_text="Seeds opening/closing checklists matched to your concept.",
        widget=forms.Select(attrs={"class": "field"}),
    )

    def clean_email(self):
        email = self.cleaned_data["email"].strip().lower()
        if get_user_model().objects.filter(username=email).exists():
            raise ValidationError("An account with that email already exists.")
        return email

    def clean_password(self):
        password = self.cleaned_data["password"]
        validate_password(password)
        return password

    def clean_industry_pack(self):
        return self.cleaned_data.get("industry_pack") or "full_service"


class ReasonForm(forms.Form):
    """A real, operator-typed reason.

    Skip/force/cancel previously shipped a hardcoded hidden value, so the audit
    trail recorded the same constant string for every override.
    """

    reason = forms.CharField(
        min_length=3,
        max_length=240,
        strip=True,
        widget=forms.TextInput(attrs={"class": "field", "placeholder": "Reason (required)"}),
    )


class ShiftActionForm(forms.Form):
    reason = forms.CharField(min_length=3, max_length=240, strip=True, required=False)

    def __init__(self, *args, requires_reason: bool = False, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["reason"].required = requires_reason


class EvidenceForm(forms.ModelForm):
    class Meta:
        model = EvidenceArtifact
        fields = ["kind", "text_value", "numeric_value", "file", "captured_offline"]
        widgets = {
            "kind": forms.Select(attrs={"class": "field"}),
            "text_value": forms.Textarea(attrs={"rows": 2, "class": "field", "placeholder": "Note or reading"}),
            "numeric_value": forms.NumberInput(attrs={"class": "field", "step": "0.01", "placeholder": "Value"}),
            "file": forms.FileInput(attrs={"class": "field"}),
            "captured_offline": forms.CheckboxInput(attrs={"class": "checkbox"}),
        }


class ManagerLogForm(forms.ModelForm):
    class Meta:
        model = ManagerLogEntry
        fields = ["category", "severity", "body", "carry_forward"]
        widgets = {
            "category": forms.Select(attrs={"class": "field"}),
            "severity": forms.Select(attrs={"class": "field"}),
            "body": forms.Textarea(attrs={"rows": 3, "class": "field", "placeholder": "What should the next manager know?"}),
            "carry_forward": forms.CheckboxInput(attrs={"class": "checkbox"}),
        }


class EightySixForm(forms.ModelForm):
    class Meta:
        model = EightySixItem
        # visible_to_foh/visible_to_boh are model-level settings the dashboard
        # does not surface and create_or_update_86 does not read; declaring
        # them here only posted them as unchecked (False) on every update.
        fields = ["item_name", "state", "station", "reason", "expected_return"]
        widgets = {
            "item_name": forms.TextInput(attrs={"class": "field", "placeholder": "Item name"}),
            "state": forms.Select(attrs={"class": "field"}),
            "station": forms.Select(attrs={"class": "field"}),
            "reason": forms.TextInput(attrs={"class": "field", "placeholder": "Reason"}),
            "expected_return": forms.DateTimeInput(attrs={"type": "datetime-local", "class": "field"}),
        }

    def __init__(self, *args, location=None, **kwargs):
        super().__init__(*args, **kwargs)
        if location:
            self.fields["station"].queryset = location.stations.filter(is_active=True)


class IncidentForm(forms.ModelForm):
    class Meta:
        model = Incident
        fields = ["category", "severity", "summary", "details"]
        widgets = {
            "category": forms.Select(attrs={"class": "field"}),
            "severity": forms.Select(attrs={"class": "field"}),
            "summary": forms.TextInput(attrs={"class": "field", "placeholder": "Short summary"}),
            "details": forms.Textarea(attrs={"rows": 3, "class": "field", "placeholder": "Details and recovery notes"}),
        }


class CorrectiveActionForm(forms.ModelForm):
    class Meta:
        model = CorrectiveAction
        fields = ["kind", "severity", "title", "description"]
        widgets = {
            "kind": forms.Select(attrs={"class": "field"}),
            "severity": forms.Select(attrs={"class": "field"}),
            "title": forms.TextInput(attrs={"class": "field", "placeholder": "What needs fixing?"}),
            "description": forms.Textarea(attrs={"rows": 2, "class": "field", "placeholder": "Details"}),
        }


class InviteForm(forms.Form):
    """Invite a teammate to a location. Tier is capped below owner."""

    from .enums import CapabilityTier as _Tier

    email = forms.EmailField(
        widget=forms.EmailInput(attrs={"class": "field", "placeholder": "teammate@email.com"})
    )
    capability_tier = forms.TypedChoiceField(
        coerce=int,
        choices=[(_Tier.STAFF, "Staff"), (_Tier.MANAGER, "Manager")],
        initial=_Tier.STAFF,
        widget=forms.Select(attrs={"class": "field"}),
    )


class AcceptInviteForm(forms.Form):
    """Set up a brand-new account when accepting an invitation."""

    name = forms.CharField(
        max_length=150, required=False,
        widget=forms.TextInput(attrs={"class": "field", "placeholder": "Your name (optional)"}),
    )
    password = forms.CharField(
        widget=forms.PasswordInput(attrs={"class": "field", "placeholder": "Choose a password"}),
    )

    def clean_password(self):
        password = self.cleaned_data["password"]
        validate_password(password)
        return password


class SimulatedCardForm(forms.Form):
    """A sandbox card-entry form. No real card is ever processed: the number is
    validated for shape, its brand + last four are kept, and the digits are
    dropped. Certain test tails decline (see ``billing.FAKE_DECLINE_CARDS``)."""

    card_number = forms.CharField(
        max_length=25,
        widget=forms.TextInput(
            attrs={"class": "field", "placeholder": "4242 4242 4242 4242", "inputmode": "numeric",
                   "autocomplete": "off"}
        ),
    )
    exp = forms.CharField(
        max_length=5,
        widget=forms.TextInput(attrs={"class": "field", "placeholder": "MM/YY", "autocomplete": "off"}),
    )
    cvc = forms.CharField(
        max_length=4,
        widget=forms.TextInput(attrs={"class": "field", "placeholder": "CVC", "autocomplete": "off"}),
    )


class NotificationPreferenceForm(forms.ModelForm):
    class Meta:
        model = NotificationPreference
        fields = [
            "daily_digest",
            "email_immediate",
            "sms_immediate",
            "push_immediate",
            "phone_number",
        ]
        labels = {
            "daily_digest": "Email me a daily briefing",
            "email_immediate": "Email me immediately for urgent alerts",
            "sms_immediate": "Text me for urgent alerts",
            "push_immediate": "Browser push for urgent alerts",
            "phone_number": "Mobile number for SMS",
        }
        help_texts = {
            "daily_digest": "Overdue corrective actions, open incidents, and certification gaps, once a day.",
            "email_immediate": "Escalations and expiring certifications, the moment they happen.",
            "sms_immediate": "Requires a phone number. Uses your configured SMS provider.",
            "push_immediate": "Uses a browser push subscription when installed as a PWA.",
            "phone_number": "E.164 preferred (e.g. +15551234567).",
        }
        widgets = {
            "phone_number": forms.TextInput(
                attrs={"class": "field", "placeholder": "+15551234567", "autocomplete": "tel"}
            ),
        }


class LaborIntegrationForm(forms.Form):
    """Connect a labor scheduler (API key + provider-specific config)."""

    provider = forms.ChoiceField(
        choices=[(p, PROVIDER_LABELS[p]) for p in LABOR_PROVIDERS],
        widget=forms.Select(attrs={"class": "field"}),
    )
    api_key = forms.CharField(
        widget=forms.PasswordInput(
            attrs={"class": "field", "placeholder": "API key / access token", "autocomplete": "off"},
            render_value=False,
        ),
    )
    company_id = forms.CharField(
        required=False,
        label="Company / org / store ID",
        help_text="7shifts company_id, HotSchedules store_id, Sling organization_id, or When I Work location_id.",
        widget=forms.TextInput(attrs={"class": "field", "placeholder": "Provider location/company id"}),
    )
