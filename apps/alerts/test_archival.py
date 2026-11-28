from django.test import TestCase
from django.urls import reverse

from apps.alerts.models import Alert, AlertRule
from apps.dashboard.services import build_team_operations_dashboard
from apps.devices.models import Device, Site, SiteMembershipAccess
from apps.events.models import EmailDelivery
from apps.maintenance.models import MaintenanceTicket
from apps.teams.models import Membership, Team
from apps.teams.roles import ROLE_MANAGER, ROLE_OPERATOR, ROLE_OWNER
from apps.users.models import CustomUser


class AlertArchivalTests(TestCase):
    def setUp(self):
        self.team = Team.objects.create(name="Alert cleanup", slug="alert-cleanup")
        self.site = Site.objects.create(team=self.team, name="Plant A")
        self.device = Device.objects.create(team=self.team, site=self.site, name="Power meter")
        self.owner = CustomUser.objects.create_user(username="owner", email="owner@example.com", password="pwd")
        Membership.objects.create(team=self.team, user=self.owner, role=ROLE_OWNER)
        self.rule = AlertRule.objects.create(
            team=self.team,
            site=self.site,
            device=self.device,
            name="High power",
            telemetry_key="active_power",
            condition="gt",
            threshold=1200,
            notify_email=False,
        )
        self.active = Alert.objects.create(team=self.team, rule=self.rule, device=self.device, trigger_value=1500)
        self.resolved = Alert.objects.create(
            team=self.team, rule=self.rule, device=self.device, trigger_value=1300, status="resolved"
        )
        self.client.force_login(self.owner)

    def url(self, name, *args):
        return reverse(f"web_team:alerts:{name}", args=[self.team.slug, *args])

    def test_resolved_alert_can_be_archived_and_restored_without_deleting_history(self):
        delivery = EmailDelivery.objects.create(
            team=self.team,
            alert=self.resolved,
            recipient="owner@example.com",
            notification_type=EmailDelivery.NotificationType.ALERT_TRIGGERED,
        )
        current = self.client.get(self.url("alert_list"))
        self.assertContains(current, f'id="alert-row-{self.resolved.pk}"')
        self.assertContains(current, 'id="select-all-alerts"')
        self.assertContains(current, f'name="alert_ids" value="{self.resolved.pk}"')
        self.assertContains(current, f'name="alert_ids" value="{self.active.pk}"')
        self.assertContains(current, 'data-alert-status="active" class="checkbox checkbox-sm hidden"')
        self.assertEqual(self.client.get(self.url("archive_alert", self.resolved.pk)).status_code, 405)

        response = self.client.post(self.url("archive_alert", self.resolved.pk))
        self.assertRedirects(response, self.url("alert_list"))
        self.resolved.refresh_from_db()
        self.assertIsNotNone(self.resolved.archived_at)
        self.assertEqual(self.resolved.archived_by, self.owner)
        self.assertTrue(Alert.objects.filter(pk=self.resolved.pk).exists())
        self.assertEqual(EmailDelivery.objects.get(pk=delivery.pk).alert_id, self.resolved.pk)
        self.assertNotContains(self.client.get(self.url("alert_list")), f'id="alert-row-{self.resolved.pk}"')
        self.assertNotIn(self.resolved, build_team_operations_dashboard(self.team)["recent_alerts"])

        archived = self.client.get(self.url("alert_list"), {"view": "archived"})
        self.assertContains(archived, f'id="alert-row-{self.resolved.pk}"')
        self.assertContains(archived, "Restore")
        self.assertContains(archived, "Delete permanently")
        self.assertEqual(self.client.post(self.url("restore_alert", self.resolved.pk)).status_code, 302)
        self.resolved.refresh_from_db()
        self.assertIsNone(self.resolved.archived_at)
        self.assertIsNone(self.resolved.archived_by)
        self.assertContains(self.client.get(self.url("alert_list")), f'id="alert-row-{self.resolved.pk}"')

    def test_only_resolved_alerts_can_be_archived_and_actions_are_permission_scoped(self):
        self.assertEqual(self.client.post(self.url("archive_alert", self.active.pk)).status_code, 404)
        self.assertEqual(self.client.post(self.url("restore_alert", self.resolved.pk)).status_code, 404)
        self.assertEqual(self.client.post(self.url("delete_alert", self.active.pk)).status_code, 404)

        operator = CustomUser.objects.create_user(username="operator", email="operator@example.com", password="pwd")
        Membership.objects.create(team=self.team, user=operator, role=ROLE_OPERATOR)
        self.client.force_login(operator)
        self.assertEqual(self.client.post(self.url("archive_alert", self.resolved.pk)).status_code, 403)
        self.assertEqual(self.client.post(self.url("delete_alert", self.resolved.pk)).status_code, 403)
        self.assertNotContains(self.client.get(self.url("alert_list")), 'id="alert-bulk-form"')

        other_team = Team.objects.create(name="Other", slug="other-alert-team")
        other_site = Site.objects.create(team=other_team, name="Other plant")
        other_device = Device.objects.create(team=other_team, site=other_site, name="Other meter")
        other_rule = AlertRule.objects.create(
            team=other_team,
            site=other_site,
            device=other_device,
            name="Other rule",
            telemetry_key="power",
            condition="gt",
            threshold=10,
            notify_email=False,
        )
        other_alert = Alert.objects.create(
            team=other_team, rule=other_rule, device=other_device, trigger_value=12, status="resolved"
        )
        self.client.force_login(self.owner)
        self.assertEqual(self.client.post(self.url("archive_alert", other_alert.pk)).status_code, 404)
        self.assertEqual(self.client.post(self.url("delete_alert", other_alert.pk)).status_code, 404)

    def test_site_limited_manager_can_view_only_assigned_site_but_cannot_archive(self):
        manager = CustomUser.objects.create_user(username="manager", email="manager@example.com", password="pwd")
        membership = Membership.objects.create(team=self.team, user=manager, role=ROLE_MANAGER)
        SiteMembershipAccess.objects.create(team=self.team, membership=membership, site=self.site)
        hidden_site = Site.objects.create(team=self.team, name="Plant B")
        hidden_device = Device.objects.create(team=self.team, site=hidden_site, name="Hidden meter")
        hidden_rule = AlertRule.objects.create(
            team=self.team,
            site=hidden_site,
            device=hidden_device,
            name="Hidden rule",
            telemetry_key="power",
            condition="gt",
            threshold=10,
            notify_email=False,
        )
        hidden_alert = Alert.objects.create(
            team=self.team, rule=hidden_rule, device=hidden_device, trigger_value=12, status="resolved"
        )
        self.client.force_login(manager)
        page = self.client.get(self.url("alert_list"))
        self.assertContains(page, f'id="alert-row-{self.resolved.pk}"')
        self.assertNotContains(page, f'id="alert-row-{hidden_alert.pk}"')
        self.assertNotContains(page, 'id="alert-bulk-form"')
        self.assertNotContains(page, f'aria-label="Manage alert {self.rule.name}')
        self.assertEqual(self.client.post(self.url("archive_alert", hidden_alert.pk)).status_code, 403)
        self.assertEqual(self.client.post(self.url("delete_alert", hidden_alert.pk)).status_code, 403)
        self.assertEqual(
            self.client.post(
                self.url("bulk_alert_action"), {"view": "current", "action": "archive", "alert_ids": [self.resolved.pk]}
            ).status_code,
            403,
        )
        self.resolved.refresh_from_db()
        self.active.refresh_from_db()
        hidden_alert.refresh_from_db()
        self.assertIsNone(self.resolved.archived_at)
        self.assertIsNone(self.active.archived_at)
        self.assertIsNone(hidden_alert.archived_at)

    def test_bulk_archive_only_moves_resolved_alerts_and_restore_remains_available(self):
        another_resolved = Alert.objects.create(
            team=self.team, rule=self.rule, device=self.device, trigger_value=1400, status="resolved"
        )
        self.assertEqual(
            self.client.post(
                self.url("bulk_alert_action"),
                {"view": "current", "action": "archive", "alert_ids": [self.resolved.pk, another_resolved.pk]},
            ).status_code,
            302,
        )
        self.active.refresh_from_db()
        self.resolved.refresh_from_db()
        another_resolved.refresh_from_db()
        self.assertIsNone(self.active.archived_at)
        self.assertEqual(self.resolved.archived_by, self.owner)
        self.assertIsNotNone(another_resolved.archived_at)
        self.assertContains(self.client.get(self.url("alert_list")), f'name="alert_ids" value="{self.active.pk}"')
        archived = self.client.get(self.url("alert_list"), {"view": "archived"})
        self.assertContains(archived, f'id="alert-row-{self.resolved.pk}"')
        self.assertContains(archived, f'id="alert-row-{another_resolved.pk}"')
        self.assertNotContains(archived, f'id="alert-row-{self.active.pk}"')

        response = self.client.post(
            self.url("bulk_alert_action"),
            {"view": "archived", "action": "restore", "alert_ids": [self.resolved.pk, another_resolved.pk]},
        )
        self.assertRedirects(response, f"{self.url('alert_list')}?view=archived")
        self.assertFalse(
            Alert.objects.filter(pk__in=[self.resolved.pk, another_resolved.pk], archived_at__isnull=False)
        )

    def test_bulk_delete_removes_only_selected_resolved_alerts_and_clears_links(self):
        second_resolved = Alert.objects.create(
            team=self.team, rule=self.rule, device=self.device, trigger_value=1400, status="resolved"
        )
        unselected = Alert.objects.create(
            team=self.team, rule=self.rule, device=self.device, trigger_value=1450, status="resolved"
        )
        ticket = MaintenanceTicket.objects.create(
            team=self.team, device=self.device, title="Investigate", alert_reference=str(self.resolved.pk)
        )
        response = self.client.post(
            self.url("bulk_alert_action"),
            {"view": "current", "action": "delete", "alert_ids": [self.resolved.pk, second_resolved.pk]},
        )
        self.assertRedirects(response, self.url("alert_list"))
        self.assertFalse(Alert.objects.filter(pk__in=[self.resolved.pk, second_resolved.pk]).exists())
        self.assertEqual(Alert.objects.filter(pk__in=[self.active.pk, unselected.pk]).count(), 2)
        self.assertEqual(MaintenanceTicket.objects.get(pk=ticket.pk).alert_reference, "")

    def test_bulk_action_rejects_mixed_or_invalid_selection_without_partial_changes(self):
        url = self.url("bulk_alert_action")
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertEqual(self.client.post(url, {"view": "current", "action": "delete"}).status_code, 400)
        self.assertEqual(
            self.client.post(
                url,
                {"view": "current", "action": "archive", "alert_ids": [self.resolved.pk, self.active.pk]},
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                url,
                {"view": "current", "action": "delete", "alert_ids": [self.resolved.pk, self.resolved.pk]},
            ).status_code,
            400,
        )
        self.resolved.refresh_from_db()
        self.assertIsNone(self.resolved.archived_at)
        self.assertTrue(Alert.objects.filter(pk=self.resolved.pk).exists())

    def test_delete_permanently_removes_resolved_alert_and_clears_links(self):
        delivery = EmailDelivery.objects.create(
            team=self.team,
            alert=self.resolved,
            recipient="owner@example.com",
            notification_type=EmailDelivery.NotificationType.ALERT_TRIGGERED,
        )
        ticket = MaintenanceTicket.objects.create(
            team=self.team,
            device=self.device,
            title="Investigate high power",
            alert_reference=str(self.resolved.pk),
        )
        self.assertEqual(self.client.get(self.url("delete_alert", self.resolved.pk)).status_code, 405)
        current = self.client.get(self.url("alert_list"))
        self.assertContains(current, f'aria-label="Manage alert {self.rule.name} from {self.device.name}"')
        self.assertContains(current, "Delete permanently")

        response = self.client.post(self.url("delete_alert", self.resolved.pk))
        self.assertRedirects(response, self.url("alert_list"))
        self.assertFalse(Alert.objects.filter(pk=self.resolved.pk).exists())
        self.assertIsNone(EmailDelivery.objects.get(pk=delivery.pk).alert_id)
        self.assertEqual(MaintenanceTicket.objects.get(pk=ticket.pk).alert_reference, "")
        self.assertNotContains(self.client.get(self.url("alert_list")), f'id="alert-row-{self.resolved.pk}"')

    def test_archived_alert_can_be_permanently_deleted_from_archived_view(self):
        self.client.post(self.url("archive_alert", self.resolved.pk))
        response = self.client.post(self.url("delete_alert", self.resolved.pk))
        self.assertRedirects(response, f"{self.url('alert_list')}?view=archived")
        self.assertFalse(Alert.objects.filter(pk=self.resolved.pk).exists())
        self.assertNotContains(self.client.get(self.url("alert_list"), {"view": "archived"}), "Delete permanently")

    def test_unresolved_alert_has_no_cleanup_actions(self):
        page = self.client.get(self.url("alert_list"))
        self.assertNotContains(page, "Acknowledge the alert, then create a maintenance ticket")
        self.assertNotContains(page, "Review the recovery and keep monitoring")
        self.assertContains(page, f'name="alert_ids" value="{self.active.pk}"')
        self.assertEqual(self.client.post(self.url("delete_alert", self.active.pk)).status_code, 404)
        self.assertTrue(Alert.objects.filter(pk=self.active.pk).exists())

        acknowledged = Alert.objects.create(
            team=self.team, rule=self.rule, device=self.device, trigger_value=1350, status="acknowledged"
        )
        self.assertEqual(self.client.post(self.url("delete_alert", acknowledged.pk)).status_code, 404)
        self.assertTrue(Alert.objects.filter(pk=acknowledged.pk).exists())

    def test_alert_history_is_paginated(self):
        for index in range(26):
            Alert.objects.create(
                team=self.team, rule=self.rule, device=self.device, trigger_value=1300 + index, status="resolved"
            )
        first_page = self.client.get(self.url("alert_list"))
        self.assertEqual(len(first_page.context["alerts"]), 25)
        self.assertContains(first_page, "Page 1 of 2")
        second_page = self.client.get(self.url("alert_list"), {"page": 2})
        self.assertEqual(len(second_page.context["alerts"]), 3)
        self.assertEqual(first_page.content.count(b'name="alert_ids"'), 25)
        self.assertEqual(second_page.content.count(b'name="alert_ids"'), 3)
