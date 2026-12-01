from datetime import timedelta

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.devices.models import Device, Gateway, Site
from apps.teams.models import Membership, Team
from apps.teams.roles import ROLE_OWNER
from apps.users.models import CustomUser


class DeviceDirectoryTest(TestCase):
    def setUp(self):
        self.team = Team.objects.create(name="Cold Room", slug="cold-room-directory")
        self.site = Site.objects.create(team=self.team, name="Jurong Cold Room", timezone="Asia/Singapore")
        user = CustomUser.objects.create_user(
            username="directory-owner@example.com", email="directory-owner@example.com", password="testpass123"
        )
        Membership.objects.create(team=self.team, user=user, role=ROLE_OWNER)
        self.client.force_login(user)
        self.url = reverse("web_team:devices:device_list", args=[self.team.slug])

    def test_status_links_filter_by_freshness_and_show_site_time(self):
        Device.objects.create(
            team=self.team,
            site=self.site,
            name="Live sensor",
            device_type="temp_sensor",
            protocol="modbus_tcp",
            status="online",
            last_telemetry_at=timezone.now(),
        )
        Device.objects.create(
            team=self.team,
            site=self.site,
            name="Offline sensor",
            device_type="temp_sensor",
            protocol="modbus_tcp",
            status="offline",
            last_telemetry_at=timezone.now() - timedelta(hours=1),
        )

        live = self.client.get(self.url, {"status": "live"})
        self.assertContains(live, "Live sensor")
        self.assertNotContains(live, "Offline sensor")
        self.assertContains(live, "Asia/Singapore time")
        self.assertContains(live, 'aria-current="page"')

        offline = self.client.get(self.url, {"status": "offline"})
        self.assertContains(offline, "Offline sensor")
        self.assertNotContains(offline, "Live sensor")

        alarm = self.client.get(self.url, {"status": "alarm"})
        self.assertContains(alarm, "No devices match this status")

    def test_device_search_site_and_status_work_together(self):
        london = Site.objects.create(team=self.team, name="London Plant", timezone="Europe/London")
        gateway = Gateway.objects.create(team=self.team, site=london, name="London Gateway", serial_number="GW-LON")
        Device.objects.create(
            team=self.team,
            site=london,
            gateway=gateway,
            name="Chiller Pump",
            device_type="temp_sensor",
            protocol="modbus_tcp",
            last_telemetry_at=timezone.now() - timedelta(hours=1),
        )
        Device.objects.create(
            team=self.team,
            site=self.site,
            name="Chiller Fan",
            device_type="temp_sensor",
            protocol="modbus_tcp",
            last_telemetry_at=timezone.now() - timedelta(hours=1),
        )
        response = self.client.get(self.url, {"q": "chiller", "site": london.pk, "status": "offline"})
        self.assertContains(response, "Chiller Pump")
        self.assertContains(response, "Site: London Plant")
        self.assertContains(response, "Gateway: London Gateway")
        self.assertNotContains(response, "Chiller Fan")
        self.assertEqual(response.context["selected_site"], str(london.pk))
        self.assertEqual(response.context["status_filter"], "offline")

        other_team = Team.objects.create(name="Other Team", slug="other-directory")
        other_site = Site.objects.create(team=other_team, name="Private Plant")
        self.assertNotContains(response, "Private Plant")
        invalid_site = self.client.get(self.url, {"site": other_site.pk})
        self.assertEqual(len(invalid_site.context["devices"]), 0)

    def test_device_pagination_preserves_filters(self):
        for number in range(27):
            Device.objects.create(
                team=self.team,
                site=self.site,
                name=f"Meter {number:02d}",
                device_type="power_meter",
                protocol="modbus_tcp",
            )
        first = self.client.get(self.url, {"q": "Meter", "site": self.site.pk, "status": "offline"})
        self.assertEqual(len(first.context["devices"]), 25)
        self.assertContains(first, "Page 1 of 2")
        self.assertContains(first, f"site={self.site.pk}")
        self.assertContains(first, "status=offline")

        second = self.client.get(self.url, {"q": "Meter", "site": self.site.pk, "status": "offline", "page": 2})
        self.assertEqual(len(second.context["devices"]), 2)
        self.assertContains(second, "Meter 26")
        self.assertNotContains(second, "Meter 00")

    def test_gateway_search_site_and_pagination(self):
        gateway_url = reverse("web_team:devices:gateway_list", args=[self.team.slug])
        london = Site.objects.create(team=self.team, name="London Plant")
        Gateway.objects.create(
            team=self.team, site=london, name="London Gateway", serial_number="GW-LON", access_token="gateway-lon"
        )
        for number in range(27):
            Gateway.objects.create(
                team=self.team,
                site=self.site,
                name=f"North Gateway {number:02d}",
                serial_number=f"GW-N-{number:02d}",
                access_token=f"gateway-north-{number:02d}",
            )
        filtered = self.client.get(gateway_url, {"q": "gateway", "site": london.pk})
        self.assertContains(filtered, "London Gateway")
        self.assertNotContains(filtered, "North Gateway 00")

        first = self.client.get(gateway_url, {"q": "North Gateway", "site": self.site.pk})
        self.assertEqual(len(first.context["gateways"]), 25)
        self.assertContains(first, "Page 1 of 2")
        self.assertContains(first, f"site={self.site.pk}")
        second = self.client.get(gateway_url, {"q": "North Gateway", "site": self.site.pk, "page": 2})
        self.assertEqual(len(second.context["gateways"]), 2)
        self.assertContains(second, "North Gateway 26")
        self.assertNotContains(second, "North Gateway 00")
