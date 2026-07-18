from django import forms

from .models import CorrectiveAction, EightySixItem, EvidenceArtifact, Incident, ManagerLogEntry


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
