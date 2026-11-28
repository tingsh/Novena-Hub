from urllib.parse import urlencode

from django.contrib import messages
from django.db import transaction
from django.db.models import Q
from django.http import Http404, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.views.decorators.http import require_POST
from django.views.generic import CreateView, DeleteView, ListView, UpdateView

from apps.devices.datapoint_maps import effective_register_map
from apps.devices.models import Device
from apps.devices.solution_profiles import recommended_alerts_for_device
from apps.maintenance.models import MaintenanceTicket
from apps.teams.decorators import require_permission
from apps.teams.mixins import PermissionRequiredMixin
from apps.teams.roles import visible_site_ids, visible_sites

from .forms import AlertRuleForm
from .models import Alert, AlertRule


def _visible_alerts(request):
    return visible_sites(Alert.objects.filter(team=request.team), request.user, request.team, lookup="device__site_id")


class AlertListView(PermissionRequiredMixin, ListView):
    permission_required = "view_dashboard"
    model = Alert
    template_name = "alerts/alert_list.html"
    context_object_name = "alerts"
    paginate_by = 25

    def get_queryset(self):
        alerts = _visible_alerts(self.request).select_related("rule", "device")
        if self.request.GET.get("view") == "archived":
            return alerts.filter(archived_at__isnull=False).order_by("-archived_at", "-pk")
        return alerts.filter(archived_at__isnull=True).order_by("-triggered_at", "-pk")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["active_tab"] = "alerts"
        ids = visible_site_ids(self.request.user, self.request.team)
        rules = AlertRule.objects.filter(team=self.request.team)
        context["rules"] = (
            rules if ids is None else rules.filter(Q(site_id__in=ids) | Q(device__site_id__in=ids)).distinct()
        )
        context["active_rule_count"] = context["rules"].filter(is_active=True).count()
        visible_alerts = _visible_alerts(self.request)
        context["show_archived"] = self.request.GET.get("view") == "archived"
        context["archived_count"] = visible_alerts.filter(archived_at__isnull=False).count()
        context["selectable_count"] = sum(alert.status == "resolved" for alert in context["alerts"])
        return context


@require_permission("manage_alerts")
@require_POST
def archive_alert(request, team_slug, alert_id):
    alert = get_object_or_404(_visible_alerts(request), pk=alert_id, status="resolved", archived_at__isnull=True)
    alert.archived_at = timezone.now()
    alert.archived_by = request.user
    alert.save(update_fields=["archived_at", "archived_by"])
    messages.success(request, "Resolved alert archived. You can restore it from Archived alerts.")
    return redirect("web_team:alerts:alert_list", team_slug=request.team.slug)


@require_permission("manage_alerts")
@require_POST
def restore_alert(request, team_slug, alert_id):
    alert = get_object_or_404(_visible_alerts(request), pk=alert_id, status="resolved", archived_at__isnull=False)
    alert.archived_at = None
    alert.archived_by = None
    alert.save(update_fields=["archived_at", "archived_by"])
    messages.success(request, "Alert restored to Triggered Alerts.")
    return redirect("web_team:alerts:alert_list", team_slug=request.team.slug)


@require_permission("manage_alerts")
@require_POST
def delete_alert(request, team_slug, alert_id):
    alert = get_object_or_404(_visible_alerts(request), pk=alert_id, status="resolved")
    was_archived = alert.archived_at is not None
    with transaction.atomic():
        MaintenanceTicket.objects.filter(team=request.team, alert_reference=str(alert.pk)).update(alert_reference="")
        alert.delete()
    messages.success(request, "Alert permanently deleted.")
    url = reverse("web_team:alerts:alert_list", args=[request.team.slug])
    return redirect(f"{url}?view=archived" if was_archived else url)


@require_permission("manage_alerts")
@require_POST
def bulk_alert_action(request, team_slug):
    action = request.POST.get("action")
    show_archived = request.POST.get("view") == "archived"
    allowed_actions = {"restore", "delete"} if show_archived else {"archive", "delete"}
    if action not in allowed_actions:
        return HttpResponseBadRequest("Invalid alert action.")

    raw_ids = request.POST.getlist("alert_ids")
    if not raw_ids or len(raw_ids) > 25 or any(not value.isdecimal() for value in raw_ids):
        return HttpResponseBadRequest("Select up to 25 alerts from this page.")
    alert_ids = {int(value) for value in raw_ids}
    if len(alert_ids) != len(raw_ids):
        return HttpResponseBadRequest("Select each alert once.")

    with transaction.atomic():
        alerts = _visible_alerts(request).filter(
            pk__in=alert_ids,
            status="resolved",
            archived_at__isnull=not show_archived,
        )
        if len(list(alerts.select_for_update().values_list("pk", flat=True))) != len(alert_ids):
            raise Http404("One or more alerts are unavailable. Refresh the page and try again.")
        if action == "archive":
            alerts.update(archived_at=timezone.now(), archived_by=request.user)
        elif action == "restore":
            alerts.update(archived_at=None, archived_by=None)
        else:
            MaintenanceTicket.objects.filter(team=request.team, alert_reference__in=map(str, alert_ids)).update(
                alert_reference=""
            )
            alerts.delete()

    verb = {"archive": "archived", "restore": "restored", "delete": "permanently deleted"}[action]
    messages.success(request, f"{len(alert_ids)} alert{'s' if len(alert_ids) != 1 else ''} {verb}.")
    url = reverse("web_team:alerts:alert_list", args=[request.team.slug])
    return redirect(f"{url}?view=archived" if show_archived else url)


# Alert Rule CRUD


def _suggestions_for_device(device):
    """Return editable alert ideas; reading a template never creates a rule."""
    suggestions = []
    seen = set()
    for preset in recommended_alerts_for_device(device):
        item = {
            "name": f"{device.name} {preset.name}",
            "telemetry_key": preset.key,
            "condition": preset.condition,
            "threshold": preset.threshold,
            "severity": preset.severity,
            "duration_seconds": preset.duration_seconds,
        }
        suggestions.append(item)
        seen.add((item["telemetry_key"], item["condition"], float(item["threshold"])))
    for preset in (device.template.alert_presets or []) if device.template else []:
        if not isinstance(preset, dict):
            continue
        if not all(key in preset for key in ("key", "condition", "threshold")):
            continue
        item = {
            "name": f"{device.name} {str(preset['key']).replace('_', ' ').title()}",
            "telemetry_key": preset["key"],
            "condition": preset["condition"],
            "threshold": preset["threshold"],
            "severity": preset.get("severity", "warning"),
            "duration_seconds": preset.get("duration_seconds", 0),
        }
        try:
            signature = (item["telemetry_key"], item["condition"], float(item["threshold"]))
        except (TypeError, ValueError):
            continue
        if signature not in seen:
            suggestions.append(item)
            seen.add(signature)
    return suggestions


def _suggestion_display(device, preset):
    key = preset["telemetry_key"]
    config = effective_register_map(device).get(key, {})
    if not isinstance(config, dict):
        config = {}
    label = config.get("label") or key.replace("_", " ").title()
    condition = preset["condition"]
    threshold = preset["threshold"]
    if key == "door_open" and condition == "eq":
        return "Door opens" if float(threshold) else "Door closes"
    if key == "compressor_status" and condition == "eq":
        return f"{label} turns {'on' if float(threshold) else 'off'}"
    comparison = {
        "gt": "above",
        "gte": "at or above",
        "lt": "below",
        "lte": "at or below",
        "eq": "equal to",
        "neq": "not equal to",
    }.get(condition, condition)
    unit = {"degC": "°C", "degF": "°F"}.get(config.get("unit"), config.get("unit", ""))
    number = f"{float(threshold):g}"
    return f"{label} {comparison} {number}{' ' + unit if unit else ''}"


class AlertRuleListView(PermissionRequiredMixin, ListView):
    permission_required = "view_dashboard"
    model = AlertRule
    template_name = "alerts/rule_list.html"
    context_object_name = "rules"

    def get_queryset(self):
        ids = visible_site_ids(self.request.user, self.request.team)
        rules = AlertRule.objects.filter(team=self.request.team)
        return rules if ids is None else rules.filter(Q(site_id__in=ids) | Q(device__site_id__in=ids)).distinct()

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["active_tab"] = "alert_rules"
        suggestions = []
        create_url = reverse("web_team:alerts:rule_create", args=[self.request.team.slug])
        for device in visible_sites(
            Device.objects.filter(team=self.request.team), self.request.user, self.request.team
        ).select_related("site", "template"):
            for index, preset in enumerate(_suggestions_for_device(device)):
                suggestions.append(
                    {
                        "device": device,
                        "preset": preset,
                        "display": _suggestion_display(device, preset),
                        "url": f"{create_url}?{urlencode({'device': device.pk, 'preset': index})}",
                    }
                )
        context["suggestions"] = suggestions
        return context


class AlertRuleCreateView(PermissionRequiredMixin, CreateView):
    permission_required = "manage_alerts"
    model = AlertRule
    form_class = AlertRuleForm
    template_name = "alerts/rule_form.html"

    def get_initial(self):
        initial = super().get_initial()
        initial.update({"is_active": False, "notify_email": False, "notify_whatsapp": False})
        device_id = self.request.GET.get("device")
        preset_index = self.request.GET.get("preset")
        if not device_id:
            return initial
        try:
            device = (
                Device.objects.filter(team=self.request.team, pk=device_id).select_related("site", "template").first()
            )
        except (ValueError, TypeError):
            return initial
        if not device:
            return initial
        initial.update({"device": device, "site": device.site})
        if preset_index is None:
            return initial
        try:
            index = int(preset_index)
            if index < 0:
                return initial
            preset = _suggestions_for_device(device)[index]
        except (ValueError, IndexError):
            return initial
        initial.update(preset)
        initial.update({"is_active": False, "notify_email": False})
        return initial

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["team"] = self.request.team
        return kwargs

    def form_valid(self, form):
        form.instance.team = self.request.team
        return super().form_valid(form)

    def get_success_url(self):
        return reverse_lazy("web_team:alerts:alert_list", args=[self.request.team.slug])


class AlertRuleUpdateView(PermissionRequiredMixin, UpdateView):
    permission_required = "manage_alerts"
    model = AlertRule
    form_class = AlertRuleForm
    template_name = "alerts/rule_form.html"

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["team"] = self.request.team
        return kwargs

    def get_success_url(self):
        return reverse_lazy("web_team:alerts:alert_list", args=[self.request.team.slug])


class AlertRuleDeleteView(PermissionRequiredMixin, DeleteView):
    permission_required = "manage_alerts"
    model = AlertRule
    template_name = "alerts/rule_confirm_delete.html"

    def get_success_url(self):
        return reverse_lazy("web_team:alerts:alert_list", args=[self.request.team.slug])


@require_permission("acknowledge_alerts")
@require_POST
def acknowledge_alert(request, team_slug, alert_id):
    """
    HTMX view to acknowledge an alert.
    Returns the updated alert partial or a success indicator.
    """
    alert = get_object_or_404(Alert, id=alert_id, team=request.team)
    if alert.status == "active":
        alert.status = "acknowledged"
        alert.acknowledged_at = timezone.now()
        alert.acknowledged_by = request.user
        alert.save(update_fields=["status", "acknowledged_at", "acknowledged_by"])

    # Return a partial or just the updated row
    return render(request, "alerts/partials/alert_row.html", {"alert": alert})


@require_permission("manage_alerts")
def search_team_members(request, team_slug):
    q = request.GET.get("q", "").strip()
    if not q:
        return render(request, "alerts/partials/user_search_results.html", {"users": []})

    users = request.team.members.filter(
        Q(first_name__icontains=q) | Q(last_name__icontains=q) | Q(email__icontains=q) | Q(username__icontains=q)
    )[:10]

    return render(request, "alerts/partials/user_search_results.html", {"users": users})


@require_permission("manage_maintenance")
@require_POST
def escalate_alert_to_ticket(request, team_slug, alert_id):
    """
    HTMX POST view to manually escalate an alert into a reactive maintenance ticket.
    Uses the auto_create_ticket service with force=True.
    """
    from apps.alerts.models import Alert
    from apps.maintenance.services import auto_create_ticket

    alert = get_object_or_404(Alert, id=alert_id, team=request.team)

    ticket = alert.ticket
    if not ticket:
        auto_create_ticket(alert, force=True)

    return render(request, "alerts/partials/alert_row.html", {"alert": alert})
