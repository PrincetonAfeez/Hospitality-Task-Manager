from django import forms

from .models import EightySixItem, EvidenceArtifact, Incident, ManagerLogEntry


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
        fields = ["item_name", "state", "station", "reason", "expected_return", "visible_to_foh", "visible_to_boh"]
        widgets = {
            "item_name": forms.TextInput(attrs={"class": "field", "placeholder": "Item name"}),
            "state": forms.Select(attrs={"class": "field"}),
            "station": forms.Select(attrs={"class": "field"}),
            "reason": forms.TextInput(attrs={"class": "field", "placeholder": "Reason"}),
            "expected_return": forms.DateTimeInput(attrs={"type": "datetime-local", "class": "field"}),
            "visible_to_foh": forms.CheckboxInput(attrs={"class": "checkbox"}),
            "visible_to_boh": forms.CheckboxInput(attrs={"class": "checkbox"}),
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
