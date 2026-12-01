from zoneinfo import available_timezones

from django import forms
from timezone_field.forms import TimeZoneFormField

from .models import Site

TIMEZONE_CHOICES = [("", "Select a time zone")] + [
    (zone, zone) for zone in sorted(available_timezones() - {"Factory"})
]


class SiteForm(forms.ModelForm):
    timezone = TimeZoneFormField(
        use_pytz=False,
        choices=TIMEZONE_CHOICES,
        required=True,
        label="Time zone",
    )

    class Meta:
        model = Site
        fields = ["name", "solution_profile", "site_type", "address", "country", "timezone"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["country"].required = True
        if not self.is_bound and not self.instance.pk:
            self.initial["timezone"] = ""

    def clean_timezone(self):
        return str(self.cleaned_data["timezone"])


class OnboardingSiteForm(SiteForm):
    """Keep onboarding location validation aligned with the full site form."""

    class Meta(SiteForm.Meta):
        fields = ["name", "site_type", "address", "country", "timezone"]
