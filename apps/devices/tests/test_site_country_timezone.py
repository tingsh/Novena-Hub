from django.test import SimpleTestCase

from apps.devices.models import Site
from apps.devices.site_forms import SiteForm


class SiteCountryTimezoneTests(SimpleTestCase):
    def test_all_timezones_are_available_independent_of_country(self):
        fields = {"name": "London", "solution_profile": "general_iot", "country": "GB"}
        for zone in ("Europe/London", "Asia/Singapore"):
            form = SiteForm(data={**fields, "timezone": zone})
            self.assertTrue(form.is_valid(), form.errors)
            self.assertEqual(form.cleaned_data["timezone"], zone)

        choices = dict(SiteForm().fields["timezone"].choices)
        self.assertGreater(len(choices), 400)
        self.assertIn("Europe/London", choices)
        self.assertIn("Asia/Singapore", choices)

    def test_unknown_timezone_is_rejected(self):
        form = SiteForm(
            data={"name": "Test", "solution_profile": "general_iot", "country": "SG", "timezone": "Mars/Base"}
        )
        self.assertFalse(form.is_valid())
        self.assertIn("timezone", form.errors)

    def test_existing_site_keeps_its_timezone_choice(self):
        site = Site(pk=1, name="Singapore", country="SG", timezone="Asia/Singapore")
        form = SiteForm(instance=site)
        self.assertEqual(form["timezone"].value(), "Asia/Singapore")
        self.assertIn(("Asia/Singapore", "Asia/Singapore"), list(form.fields["timezone"].choices))

    def test_country_is_required_in_site_form(self):
        form = SiteForm(data={"name": "Test", "solution_profile": "general_iot", "timezone": "Asia/Singapore"})
        self.assertFalse(form.is_valid())
        self.assertIn("country", form.errors)
