import csv
import json
import logging
import re
import uuid
from datetime import datetime
from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.hashers import make_password
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.files.storage import default_storage
from django.db import transaction
from django.db.models import Prefetch, Q
from django.http import Http404, HttpResponse, HttpResponseRedirect, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.views.decorators.http import require_POST
from django.views.generic import CreateView, DeleteView, DetailView, ListView, UpdateView

from apps.teams.decorators import require_permission
from apps.teams.mixins import PermissionRequiredMixin
from apps.teams.roles import visible_sites

from .models import (
    ControlActivation,
    Device,
    DeviceTemplate,
    Gateway,
    GatewayConfig,
    RemoteCommand,
    RemoteCommandApproval,
    RpcCommand,
    Site,
)
from .services import gateways_for_team, sites_for_team, visible_templates_for_team, with_device_alert_state
from .site_forms import SiteForm
from .tasks import generate_template_ai_task
from .template_ai import save_approved_template

logger = logging.getLogger("novena_hub")


@require_permission("view_command_audit")
def gateway_control_center(request, team_slug, pk):
    from .operator_copy import (
        event_label,
        operation_label,
        readiness_blocker_label,
        readiness_state_label,
        status_label,
    )

    gateway = get_object_or_404(Gateway, pk=pk, team=request.team)
    assessment = gateway.control_readiness_assessments.order_by("-assessed_at").first()
    if assessment:
        assessment.operator_state = readiness_state_label(assessment.state)
        assessment.operator_blockers = [readiness_blocker_label(item) for item in assessment.blockers]
    commands = list(RemoteCommand.objects.filter(team=request.team, gateway=gateway).prefetch_related("events")[:100])
    for command in commands:
        command.operator_operation = operation_label(command.operation)
        command.operator_status = status_label(command.status)
        command.operator_events = [
            {
                "happened_at": event.happened_at,
                "event": event_label(event.event_type),
                "status": status_label(event.to_status) if event.to_status else "Recorded",
            }
            for event in command.events.all()
        ]
    return render(
        request,
        "devices/control_center.html",
        {
            "gateway": gateway,
            "assessment": assessment,
            "activations": ControlActivation.objects.filter(
                team=request.team,
                device__gateway=gateway,
            ).select_related("device"),
            "approvals": RemoteCommandApproval.objects.filter(
                command__team=request.team,
                command__gateway=gateway,
                status=RemoteCommandApproval.Status.PENDING,
            ).select_related("command", "command__device"),
            "commands": commands,
        },
    )


@require_POST
@require_permission("toggle_remote_control")
def gateway_emergency_disable(request, team_slug, pk):
    gateway = get_object_or_404(Gateway, pk=pk, team=request.team)
    from .control_readiness import emergency_disable

    epoch = emergency_disable(
        team=request.team,
        actor=request.user,
        reason=request.POST.get("reason", "Emergency disable from control center"),
        gateway=gateway,
    )
    return JsonResponse(
        {
            "status": "disabled_at_hub",
            "control_epoch": epoch,
            "gateway_acknowledged": False,
            "message": (
                "New remote-control requests are blocked. The gateway has not yet confirmed the change, "
                "so verify the equipment locally before leaving the site."
            ),
        }
    )


@require_POST
@require_permission("approve_high_risk_commands")
def remote_command_approve(request, team_slug, command_id):
    command = get_object_or_404(RemoteCommand, pk=command_id, team=request.team)
    recent_value = request.session.get("remote_control_recent_auth_at")
    recent_auth_at = datetime.fromisoformat(recent_value) if recent_value else None
    mfa_value = request.session.get("remote_control_mfa_verified_at")
    mfa_verified = bool(mfa_value)
    from .control_readiness import ReadinessDenied, approve_command

    try:
        approve_command(
            command=command,
            approver=request.user,
            mfa_verified=mfa_verified,
            recent_auth_at=recent_auth_at,
            reason=request.POST.get("reason", ""),
        )
    except ReadinessDenied as exc:
        return JsonResponse({"error": str(exc), "code": exc.code}, status=409)
    return JsonResponse({"status": "queued_for_dispatch", "command_id": str(command.pk)})


@require_permission("export_command_audit")
def command_audit_export(request, format):
    commands = RemoteCommand.objects.filter(team=request.team).select_related(
        "gateway",
        "device",
        "requested_by",
    )
    records = [
        {
            "command_id": str(command.pk),
            "requested_at": command.created_at.isoformat(),
            "requester": command.actor_snapshot.get("email", ""),
            "gateway": command.gateway.serial_number,
            "device": command.device.name if command.device_id else "",
            "operation": command.operation,
            "command_key": command.command_key,
            "requested_value": command.requested_value,
            "status": command.status,
            "error_code": command.error_code,
            "error_message": command.error_message,
        }
        for command in commands
    ]
    if format == "json":
        return JsonResponse({"commands": records})
    if format != "csv":
        raise Http404
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = 'attachment; filename="remote-command-audit.csv"'
    fields = (
        list(records[0])
        if records
        else [
            "command_id",
            "requested_at",
            "requester",
            "gateway",
            "device",
            "operation",
            "command_key",
            "requested_value",
            "status",
            "error_code",
            "error_message",
        ]
    )
    writer = csv.DictWriter(response, fieldnames=fields)
    writer.writeheader()
    writer.writerows(records)
    return response


class SiteListView(PermissionRequiredMixin, ListView):
    permission_required = "view_devices"
    model = Site
    template_name = "devices/site_list.html"
    context_object_name = "sites"

    def get_queryset(self):
        return visible_sites(super().get_queryset(), self.request.user, self.request.team, lookup="id")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["active_tab"] = "sites"
        return context


class SiteDetailView(PermissionRequiredMixin, DetailView):
    permission_required = "view_devices"
    model = Site
    template_name = "devices/site_detail.html"
    context_object_name = "site"

    def get_queryset(self):
        return visible_sites(super().get_queryset(), self.request.user, self.request.team, lookup="id")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["active_tab"] = "sites"
        from apps.alerts.models import Alert
        from apps.devices.datapoint_maps import effective_register_map
        from apps.telemetry.anomaly import get_ai_insights
        from apps.telemetry.services import get_site_summary_stats

        context["stats"] = get_site_summary_stats(self.object)
        site_devices = list(with_device_alert_state(self.object.devices.select_related("template", "gateway")))
        context["direct_devices"] = [device for device in site_devices if device.gateway_id is None]
        energy_keys = {
            "active_power_total",
            "active_power",
            "power",
            "energy_import",
            "import_energy",
            "energy_import_total",
        }
        context["has_energy_readings"] = any(
            device.energy_category != "none" or energy_keys.intersection(effective_register_map(device))
            for device in site_devices
        )

        # The site inventory shows configured equipment. Discovery snapshots are historical
        # and must not be presented as a current scan or a live hardware conflict.
        context["gateway_sections"] = list(
            self.object.gateways.prefetch_related(
                Prefetch("devices", queryset=with_device_alert_state(Device.objects.all()))
            )
        )

        # Aggregate insights for all devices in the site
        site_insights = []
        for device in site_devices:
            site_insights.extend(get_ai_insights(device))
        context["ai_insights"] = site_insights[:3]  # Show top 3

        context["recent_alerts"] = Alert.objects.filter(device__site=self.object, status="active").order_by(
            "-triggered_at"
        )[:5]
        return context


class SiteCreateView(PermissionRequiredMixin, CreateView):
    permission_required = "manage_devices"
    model = Site
    form_class = SiteForm
    template_name = "devices/site_form.html"

    def form_valid(self, form):
        form.instance.team = self.request.team
        return super().form_valid(form)

    def get_success_url(self):
        return reverse_lazy("web_team:devices:site_list", args=[self.request.team.slug])


class SiteUpdateView(PermissionRequiredMixin, UpdateView):
    permission_required = "manage_devices"
    model = Site
    form_class = SiteForm
    template_name = "devices/site_form.html"

    def get_success_url(self):
        return reverse_lazy("web_team:devices:site_list", args=[self.request.team.slug])


class SiteDeleteView(PermissionRequiredMixin, DeleteView):
    permission_required = "manage_devices"
    model = Site
    template_name = "devices/site_confirm_delete.html"

    def form_valid(self, form):
        confirmation_name = self.request.POST.get("confirmation_name", "").strip()
        expected_name = self.object.name.strip()

        if confirmation_name != expected_name:
            form.add_error(None, "Type the site name exactly to confirm deletion.")
            return self.form_invalid(form)

        if self.object.gateways.exists():
            form.add_error(
                None,
                "This site still has Gateway records. Move active Gateways to another site or securely release them "
                "first. Contact Novena support to remove archived Gateway records.",
            )
            return self.form_invalid(form)

        return super().form_valid(form)

    def get_success_url(self):
        return reverse_lazy("web_team:devices:site_list", args=[self.request.team.slug])


class FleetListFilterMixin:
    paginate_by = 25

    def get_site_options(self):
        if not hasattr(self, "_site_options"):
            sites = Site.objects.filter(team=self.request.team).order_by("name", "pk")
            self._site_options = list(visible_sites(sites, self.request.user, self.request.team, lookup="id"))
        return self._site_options

    def get_search_query(self):
        return self.request.GET.get("q", "").strip()[:100]

    def get_selected_site(self):
        requested = self.request.GET.get("site", "")
        return next((str(site.pk) for site in self.get_site_options() if str(site.pk) == requested), "")

    def filter_fleet(self, queryset):
        if search_query := self.get_search_query():
            queryset = queryset.filter(name__icontains=search_query)
        if self.request.GET.get("site"):
            selected_site = self.get_selected_site()
            queryset = queryset.filter(site_id=selected_site) if selected_site else queryset.none()
        return queryset

    def get_page_filter_params(self):
        params = {}
        if search_query := self.get_search_query():
            params["q"] = search_query
        if selected_site := self.get_selected_site():
            params["site"] = selected_site
        return params

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["site_options"] = self.get_site_options()
        context["selected_site"] = self.get_selected_site()
        context["search_query"] = self.get_search_query()
        page_query = urlencode(self.get_page_filter_params())
        context["page_query_prefix"] = f"{page_query}&" if page_query else ""
        return context


class GatewayListView(FleetListFilterMixin, PermissionRequiredMixin, ListView):
    permission_required = "view_devices"
    model = Gateway
    template_name = "devices/gateway_list.html"
    context_object_name = "gateways"

    def get_queryset(self):
        gateways = visible_sites(super().get_queryset(), self.request.user, self.request.team)
        return self.filter_fleet(gateways.exclude(lifecycle_status="released").select_related("site")).order_by(
            "name", "pk"
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["active_tab"] = "gateways"
        return context


class GatewayDetailView(PermissionRequiredMixin, DetailView):
    permission_required = "view_devices"
    model = Gateway
    template_name = "devices/gateway_detail.html"
    context_object_name = "gateway"

    def get_queryset(self):
        return visible_sites(super().get_queryset(), self.request.user, self.request.team).prefetch_related(
            Prefetch("devices", queryset=with_device_alert_state(Device.objects.all()))
        )

    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        if self.object.lifecycle_status == "released":
            return HttpResponseRedirect(reverse_lazy("web_team:devices:gateway_list", args=[request.team.slug]))
        return self.render_to_response(self.get_context_data(object=self.object))

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        from apps.telemetry.models import GatewayLog

        from .firmware import available_firmware_release

        gateway = self.object
        context["release_request"] = gateway.release_requests.first()
        context["latest_activation"] = gateway.activations.first()
        context["recent_logs"] = GatewayLog.objects.filter(gateway=gateway)[:20]
        context["recent_rpc"] = RpcCommand.objects.filter(gateway=gateway)[:10]
        context["recent_configs"] = GatewayConfig.objects.filter(gateway=gateway)[:5]

        latest_release = available_firmware_release(gateway)
        if latest_release:
            context["update_available"] = True
            context["latest_release"] = latest_release
            context["ota_signing_ready"] = (
                latest_release.is_signed and latest_release.expires_at and latest_release.expires_at > timezone.now()
            ) or bool(getattr(settings, "NOVENA_OTA_SIGNING_PRIVATE_KEY", ""))
            context["firmware_update_ready"] = context["ota_signing_ready"]

        return context


class GatewayCreateView(PermissionRequiredMixin, CreateView):
    permission_required = "manage_devices"
    model = Gateway
    fields = ["site", "name", "serial_number"]
    template_name = "devices/gateway_form.html"

    def get_form(self, form_class=None):
        form = super().get_form(form_class)
        form.fields["site"].queryset = sites_for_team(self.request.team)
        return form

    def post(self, request, *args, **kwargs):
        from django.shortcuts import redirect

        from .services import GatewayClaimError, claim_gateway_for_team

        self.object = None
        form = self.get_form()
        claim_code = request.POST.get("claim_code", "").strip().upper()

        if not claim_code:
            form.add_error(None, "Claim code is required. Check the sticker on your gateway.")
            return self.form_invalid(form)

        if not form.is_valid():
            return self.form_invalid(form)

        site = form.cleaned_data["site"]
        if site.team != request.team:
            form.add_error("site", "Select a site that belongs to the current team.")
            return self.form_invalid(form)

        try:
            self.object = claim_gateway_for_team(
                request.team,
                site,
                form.cleaned_data["name"],
                form.cleaned_data["serial_number"],
                claim_code,
            )
        except GatewayClaimError as e:
            form.add_error(None, str(e))
            return self.form_invalid(form)

        return redirect(self.get_success_url())

    def get_success_url(self):
        return reverse_lazy("web_team:devices:gateway_detail", args=[self.request.team.slug, self.object.pk])


class GatewayUpdateView(PermissionRequiredMixin, UpdateView):
    permission_required = "manage_devices"
    model = Gateway
    # The appliance identity and observed connectivity state are managed by the
    # claim/heartbeat flows. Allowing either to be edited here can strand a
    # gateway under an identity that its MQTT credentials do not own or display
    # a customer-selected status that contradicts the latest heartbeat.
    fields = ["site", "name"]
    template_name = "devices/gateway_form.html"

    def get_form(self, form_class=None):
        form = super().get_form(form_class)
        form.fields["site"].queryset = sites_for_team(self.request.team)
        return form

    def get_success_url(self):
        return reverse_lazy("web_team:devices:gateway_list", args=[self.request.team.slug])


class GatewayDeleteView(PermissionRequiredMixin, DeleteView):
    permission_required = "manage_devices"
    model = Gateway
    template_name = "devices/gateway_confirm_delete.html"

    def get_queryset(self):
        return super().get_queryset().exclude(lifecycle_status="released")

    def form_valid(self, form):
        confirmation_serial = self.request.POST.get("confirmation_serial", "").strip().upper()
        expected_serial = self.object.serial_number.strip().upper()

        if confirmation_serial != expected_serial:
            form.add_error(None, "Type the gateway serial number exactly to confirm deletion.")
            return self.form_invalid(form)

        from .gateway_release import request_gateway_release

        request_gateway_release(self.object, requested_by=self.request.user)
        return HttpResponseRedirect(
            reverse_lazy("web_team:devices:gateway_detail", args=[self.request.team.slug, self.object.pk])
        )

    def get_success_url(self):
        return reverse_lazy("web_team:devices:gateway_list", args=[self.request.team.slug])


# ── Gateway Management Views (Cloud ↔ Edge) ────────────────────────────


@require_permission("manage_devices")
@require_POST
def gateway_retry_activation(request, team_slug, pk):
    from .activation import reissue_activation_for_gateway

    gateway = Gateway.objects.get(pk=pk, team=request.team)
    return_to_setup = (
        request.POST.get("return_to_setup") == "1" and request.session.get("onboarding_gateway_id") == gateway.pk
    )
    try:
        reissue_activation_for_gateway(gateway, force=not return_to_setup)
    except ValueError as exc:
        messages.error(request, str(exc))
    else:
        messages.info(request, "Novena is securely retrying Gateway activation.")
    if return_to_setup:
        return HttpResponseRedirect(reverse_lazy("web_team:onboarding:step_2b_wait", args=[team_slug]))
    return HttpResponseRedirect(reverse_lazy("web_team:devices:gateway_detail", args=[team_slug, pk]))


@require_permission("manage_devices")
@require_POST
def gateway_rotate_password(request, team_slug, pk):
    """Rotate the MQTT password for a gateway."""
    import secrets

    from apps.telemetry.mqtt_publisher import publish_credential_rotation

    from .mqtt_provisioning import rotate_gateway_password

    gateway = Gateway.objects.get(pk=pk, team=request.team)

    if gateway.lifecycle_status in {"release_pending", "released"}:
        return JsonResponse(
            {"code": "gateway_quarantined", "error": "This Gateway is being securely released."},
            status=409,
        )

    if gateway.status != "online":
        return JsonResponse({"error": "Gateway must be online to rotate password."}, status=400)

    new_password = secrets.token_urlsafe(32)

    # 1. Update Mosquitto dynsec client password
    rotate_gateway_password(gateway, new_password)

    # 2. Publish new credentials to Edge via provision topic
    publish_credential_rotation(gateway, new_password)

    # 3. Update Cloud DB
    gateway.mqtt_password = make_password(new_password)
    gateway.credential_rotation_status = "pending"
    gateway.save(update_fields=["mqtt_password", "credential_rotation_status"])

    logger.info("Password rotated for gateway %s", gateway.serial_number)

    # Return HTMX-friendly response
    if request.headers.get("HX-Request"):
        return HttpResponse(
            '<div class="flex items-center gap-2 text-sm text-green-600 dark:text-green-400 font-medium">'
            '<i class="fa fa-check-circle"></i> Password rotated successfully. Gateway will reconnect shortly.'
            "</div>"
        )
    return JsonResponse({"status": "rotated", "gateway": gateway.serial_number})


@require_permission("request_low_risk_commands")
@require_POST
def gateway_send_rpc(request, team_slug, pk):
    """Send an RPC command to a gateway from the dashboard."""
    from .remote_control import CommandDenied, request_remote_command

    gateway = Gateway.objects.get(pk=pk, team=request.team)
    method = request.POST.get("method")
    if method == "update_firmware":
        return JsonResponse(
            {"error": "Firmware updates must use the signed OTA release endpoint."},
            status=400,
        )
    try:
        params = json.loads(request.POST.get("params", "{}"))
        command = request_remote_command(
            gateway=gateway,
            operation=method,
            requested_by=request.user,
            params=params,
            reason=request.POST.get("reason", ""),
        )
    except (CommandDenied, json.JSONDecodeError) as exc:
        from .operator_copy import customer_safe_control_error

        return JsonResponse(
            {
                "error": customer_safe_control_error(getattr(exc, "code", "invalid_request")),
                "code": getattr(exc, "code", "invalid_request"),
            },
            status=403 if getattr(exc, "code", "") == "permission_denied" else 400,
        )

    return JsonResponse({"command_id": str(command.pk), "method": method, "status": command.status})


@require_permission("manage_devices")
@require_POST
def gateway_push_config(request, team_slug, pk):
    """Push a config update to a gateway."""
    from .gateway_config_delivery import GatewayConfigUnsupported, queue_gateway_config

    gateway = Gateway.objects.get(pk=pk, team=request.team)
    action = request.POST.get("action", "full_update")
    if action not in {"full_update", "connector_update", "connector_add", "connector_remove"}:
        return JsonResponse({"code": "invalid_action", "message": "Choose a supported settings action."}, status=400)
    try:
        config = json.loads(request.POST.get("config", ""))
    except (TypeError, json.JSONDecodeError):
        return JsonResponse({"code": "invalid_config", "message": "Settings must be valid JSON."}, status=400)
    if not isinstance(config, dict) or not config:
        return JsonResponse({"code": "invalid_config", "message": "Settings must be a non-empty object."}, status=400)

    try:
        config_record = queue_gateway_config(gateway, action, config)
    except GatewayConfigUnsupported as exc:
        return JsonResponse({"code": "gateway_update_required", "message": str(exc)}, status=409)
    except ValueError as exc:
        return JsonResponse({"code": "invalid_config", "message": str(exc)}, status=400)

    gateway.lifecycle_status = "commissioning"
    gateway.save(update_fields=["lifecycle_status"])

    return JsonResponse(
        {
            "request_id": str(config_record.request_id),
            "revision": config_record.revision,
            "action": action,
            "status": config_record.status,
        },
        status=202,
    )


@require_permission("manage_devices")
@require_POST
def gateway_retry_config(request, team_slug, pk, config_pk):
    from .gateway_config_delivery import GatewayConfigUnsupported, retry_gateway_config

    config_record = GatewayConfig.objects.select_related("gateway").get(
        pk=config_pk,
        gateway_id=pk,
        team=request.team,
    )
    try:
        replacement = retry_gateway_config(config_record)
    except GatewayConfigUnsupported as exc:
        messages.error(request, str(exc))
    except ValueError as exc:
        messages.info(request, str(exc))
    else:
        messages.info(request, f"Settings revision {replacement.revision} is queued for secure delivery.")
    return HttpResponseRedirect(reverse_lazy("web_team:devices:gateway_detail", args=[team_slug, pk]))


@require_permission("view_devices")
def gateway_logs(request, team_slug, pk):
    """View gateway logs with optional level filter."""
    from apps.telemetry.models import GatewayLog

    gateway = Gateway.objects.get(pk=pk, team=request.team)
    level = request.GET.get("level")

    logs = GatewayLog.objects.filter(gateway=gateway)
    if level:
        logs = logs.filter(level=level)
    logs = logs[:200]

    return render(
        request,
        "devices/gateway_logs.html",
        {"gateway": gateway, "logs": logs, "current_level": level},
    )


@require_permission("view_devices")
def gateway_rpc_history(request, team_slug, pk):
    """View RPC command history for a gateway."""
    gateway = Gateway.objects.get(pk=pk, team=request.team)
    commands = RpcCommand.objects.filter(gateway=gateway)[:50]

    return render(
        request,
        "devices/gateway_rpc_history.html",
        {"gateway": gateway, "commands": commands},
    )


@require_permission("request_low_risk_commands")
@require_POST
def device_rpc_command(request, team_slug, gateway_pk, device_pk):
    """Compatibility endpoint: routes customer device RPC through DeviceCommand audit."""
    from .remote_control_protocol import canonical_device_operation
    from .services import send_device_command

    try:
        operation = canonical_device_operation(request.POST.get("method"))
        params = json.loads(request.POST.get("params", "{}"))
        if not isinstance(params, dict):
            raise ValueError("Command params must be an object.")
        if set(params) - {"command_key", "value"}:
            raise ValueError("Raw register parameters are not accepted.")
        key = params.get("command_key")
        if not key:
            raise ValueError("A mapped canonical device command key is required.")
        command_type = "write" if operation == "write_device" else "read"
        gateway = Gateway.objects.get(pk=gateway_pk, team=request.team)
        device = Device.objects.get(pk=device_pk, gateway=gateway)
        command = send_device_command(
            device,
            request.user,
            key,
            params.get("value"),
            command_type=command_type,
        )
    except (ValueError, json.JSONDecodeError) as exc:
        from .operator_copy import customer_safe_control_error

        return JsonResponse(
            {
                "error": customer_safe_control_error(getattr(exc, "code", "invalid_request")),
                "code": getattr(exc, "code", "invalid_request"),
            },
            status=400,
        )

    return JsonResponse(
        {
            "request_id": str(command.rpc_command.request_id) if command.rpc_command else None,
            "transaction_id": str(command.transaction_id),
            "method": operation,
            "device": device.name,
            "status": command.status,
        }
    )


@require_permission("view_devices")
def device_rpc_status(request, team_slug, gateway_pk, device_pk, request_id):
    """Poll the status of an RPC command sent to a device."""
    rpc = RpcCommand.objects.filter(
        gateway__pk=gateway_pk,
        gateway__team=request.team,
        request_id=request_id,
    ).first()

    if not rpc:
        return JsonResponse(
            {"status": "not_found", "result": None, "error": "This equipment request could not be found."},
            status=404,
        )

    return JsonResponse(
        {
            "status": rpc.status,
            "result": rpc.result,
            "error": rpc.error_message or None,
        }
    )


@require_permission("view_devices")
def gateway_rpc_status(request, team_slug, gateway_pk, request_id):
    """Poll the status of an RPC command sent to a gateway."""
    rpc = RpcCommand.objects.filter(
        gateway__pk=gateway_pk,
        gateway__team=request.team,
        request_id=request_id,
    ).first()

    if not rpc:
        return JsonResponse(
            {"status": "not_found", "result": None, "error": "This gateway request could not be found."},
            status=404,
        )

    return JsonResponse(
        {
            "status": rpc.status,
            "result": rpc.result,
            "error": rpc.error_message or None,
        }
    )


class DeviceListView(FleetListFilterMixin, PermissionRequiredMixin, ListView):
    permission_required = "view_devices"
    model = Device
    template_name = "devices/device_list.html"
    context_object_name = "devices"

    def get_status_filter(self):
        selected = self.request.GET.get("status", "all")
        return selected if selected in {"all", "live", "delayed", "offline", "alarm"} else "all"

    def get_queryset(self):
        devices = with_device_alert_state(
            visible_sites(super().get_queryset(), self.request.user, self.request.team).select_related(
                "site", "gateway", "template"
            )
        )
        devices = self.filter_fleet(devices).order_by("name", "pk")
        selected = self.get_status_filter()
        if selected == "alarm":
            return devices.filter(_has_unresolved_alert=True)
        if selected != "all":
            return [device for device in devices if device.freshness.status == selected]
        return devices

    def get_page_filter_params(self):
        params = super().get_page_filter_params()
        if (selected := self.get_status_filter()) != "all":
            params["status"] = selected
        return params

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["status_filter"] = self.get_status_filter()
        context["active_tab"] = "devices"
        return context


class DeviceDetailView(PermissionRequiredMixin, DetailView):
    permission_required = "view_devices"
    model = Device
    template_name = "devices/device_detail.html"
    context_object_name = "device"

    def get_queryset(self):
        return with_device_alert_state(visible_sites(super().get_queryset(), self.request.user, self.request.team))

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        from apps.dashboard.services import build_device_dashboard_context
        from apps.subscriptions.enforcement import get_latency_limit_for_team
        from apps.telemetry.anomaly import get_ai_insights

        dashboard_context = build_device_dashboard_context(self.object)
        context.update(dashboard_context)
        context["ai_insights"] = get_ai_insights(self.object)
        context["recent_commands"] = self.object.commands.all().order_by("-requested_at")[:10]
        from .freshness import device_freshness_thresholds

        context["device_delayed_seconds"], context["device_offline_seconds"] = device_freshness_thresholds(self.object)
        context["remote_control_enabled"] = (
            self.request.team.remote_control_mode == self.request.team.RemoteControlMode.CONTROLLED
        )

        latency_limit_seconds = get_latency_limit_for_team(self.object.team)
        context["telemetry_fallback_interval_ms"] = int(max(5.0, latency_limit_seconds) * 1000)

        # Backward compatibility for existing control JavaScript/template code.
        context["writable_keys"] = [
            {"key": reg["key"], "label": reg["label"], "type": reg["config"].get("control", "toggle")}
            for reg in context["writable_registers"]
        ]

        if self.object.gateway_id:
            context["command_url"] = reverse_lazy(
                "web_team:devices:device_send_command",
                args=[self.request.team.slug, self.object.pk],
            )
            context["rpc_url"] = reverse_lazy(
                "web_team:devices:device_rpc_command",
                args=[self.request.team.slug, self.object.gateway_id, self.object.pk],
            )
        else:
            context["command_url"] = ""
            context["rpc_url"] = ""

        return context


# ... existing views ...


@require_permission("request_low_risk_commands")
def device_send_command(request, team_slug, pk):
    from django.shortcuts import get_object_or_404

    from .remote_control_protocol import canonical_device_operation

    try:
        submitted_method = request.POST.get("method") or request.POST.get("command_type") or request.POST.get("type")
        operation = canonical_device_operation(submitted_method)
        command_type = "write" if operation == "write_device" else "read"
        key = request.POST.get("key") or request.POST.get("command_key")
        raw_value = request.POST.get("value")
        if request.POST.get("params"):
            submitted = json.loads(request.POST.get("params", "{}"))
            if not isinstance(submitted, dict) or set(submitted) - {"command_key", "value"}:
                raise ValueError("Raw register parameters are not accepted.")
            key = submitted.get("command_key", key)
            raw_value = submitted.get("value", raw_value)
        if not key:
            raise ValueError("A mapped canonical device command key is required.")
        device = get_object_or_404(Device, pk=pk, team=request.team)
        from .services import send_device_command

        command = send_device_command(
            device,
            request.user,
            key,
            raw_value,
            command_type=command_type,
        )
        if request.headers.get("HX-Request"):
            return render(request, "devices/partials/command_status_badge.html", {"command": command})
        return JsonResponse(
            {
                "transaction_id": str(command.transaction_id),
                "status": command.status,
                "command_type": command.command_type,
                "command_key": command.command_key,
                "rpc_request_id": str(command.rpc_command.request_id) if command.rpc_command else None,
            }
        )
    except Exception as e:
        from django.utils.html import escape

        from .operator_copy import customer_safe_device_error

        safe_error = customer_safe_device_error(str(e), code=getattr(e, "code", ""))
        if request.headers.get("HX-Request"):
            return HttpResponse(f'<span class="text-error text-xs font-bold">{escape(safe_error)}</span>', status=400)
        return JsonResponse({"error": safe_error}, status=400)


@require_permission("view_devices")
def device_command_status(request, team_slug, pk, tx_id):
    from django.shortcuts import get_object_or_404

    from .models import DeviceCommand

    command = get_object_or_404(DeviceCommand, transaction_id=tx_id, team=request.team)
    if request.GET.get("format") == "json" or "application/json" in request.headers.get("Accept", ""):
        from .operator_copy import customer_safe_device_error

        result = command.response_payload.get("result") if isinstance(command.response_payload, dict) else None
        return JsonResponse(
            {
                "transaction_id": str(command.transaction_id),
                "status": command.status,
                "command_type": command.command_type,
                "command_key": command.command_key,
                "result": result,
                "response_payload": command.response_payload,
                "error": customer_safe_device_error(command.error_message) if command.error_message else None,
            }
        )
    return render(request, "devices/partials/command_status_badge.html", {"command": command})


class DeviceCreateView(PermissionRequiredMixin, CreateView):
    permission_required = "manage_devices"
    model = Device
    fields = ["gateway", "site", "template", "name", "device_type", "protocol", "energy_category", "connection_config"]
    template_name = "devices/device_form.html"

    def dispatch(self, request, *args, **kwargs):
        # Enforce device limits
        from apps.subscriptions.enforcement import can_add_device, get_device_limit_for_team

        if not can_add_device(request.team):
            limit = get_device_limit_for_team(request.team)
            count = Device.objects.filter(team=request.team).count()
            return render(
                request,
                "devices/upgrade_required.html",
                {
                    "limit": limit,
                    "count": count,
                },
            )
        return super().dispatch(request, *args, **kwargs)

    def get_form(self, form_class=None):
        form = super().get_form(form_class)
        form.fields["gateway"].queryset = gateways_for_team(self.request.team)
        form.fields["site"].queryset = sites_for_team(self.request.team)
        form.fields["template"].queryset = visible_templates_for_team(self.request.team)
        return form

    def form_valid(self, form):
        gateway = form.cleaned_data.get("gateway")
        site = form.cleaned_data.get("site")
        if gateway and site and gateway.site_id != site.id:
            form.add_error("gateway", "Select a gateway that belongs to the selected site.")
            return self.form_invalid(form)
        form.instance.team = self.request.team
        response = super().form_valid(form)
        if self.object.template:
            from .datapoint_maps import ensure_device_datapoint_map

            ensure_device_datapoint_map(self.object)
        return response

    def get_success_url(self):
        if self.object.template:
            return reverse_lazy(
                "web_team:devices:device_datapoint_mapping",
                args=[self.request.team.slug, self.object.pk],
            )
        return reverse_lazy("web_team:devices:device_list", args=[self.request.team.slug])


class DeviceUpdateView(PermissionRequiredMixin, UpdateView):
    permission_required = "manage_devices"
    model = Device
    fields = ["name"]
    template_name = "devices/device_form.html"

    def get_success_url(self):
        return reverse_lazy("web_team:devices:device_detail", args=[self.request.team.slug, self.object.pk])


@require_permission("manage_devices")
def device_datapoint_mapping(request, team_slug, pk):
    """Edit, live-test, and explicitly confirm a programmable device's signals."""
    from apps.subscriptions.enforcement import get_telemetry_limit_for_team

    from .datapoint_maps import (
        clone_device_datapoint_map,
        confirm_device_datapoint_map,
        datapoints_from_csv,
        datapoints_to_csv,
        ensure_device_datapoint_map,
        mapping_checksum,
        register_map_to_datapoints,
        rollback_device_datapoint_map,
        save_device_datapoint_map,
    )
    from .deployment_setup import (
        append_setup_event,
        get_or_create_setup_run,
        start_validation,
        sync_setup_run,
    )
    from .models import DeploymentSetupItem, DeviceDatapointMap, DeviceDatapointMapRevision, TemplateShareSubmission

    device = get_object_or_404(
        Device.objects.select_related("template", "gateway", "site"),
        pk=pk,
        team=request.team,
    )
    if not device.gateway or not device.template:
        messages.info(request, "Connect this equipment and choose a template first.")
        return redirect("web_team:devices:device_detail", team_slug=team_slug, pk=device.pk)

    mapping = ensure_device_datapoint_map(device)
    run = get_or_create_setup_run(team=request.team, gateway=device.gateway, initiated_by=request.user)
    item, _ = DeploymentSetupItem.objects.get_or_create(
        team=request.team,
        run=run,
        device=device,
        defaults={
            "selected_template": device.template,
            "connection": device.connection_config,
            "candidate_data": {
                "signature": device.name,
                "connection": device.protocol,
                "interface": device.port or "",
            },
            "state": DeploymentSetupItem.State.TEMPLATE_SELECTED,
        },
    )
    run = sync_setup_run(run)
    mapping.refresh_from_db()
    item.refresh_from_db()

    if request.method == "POST":
        action = request.POST.get("action", "save")
        try:
            if action == "export_csv":
                response = HttpResponse(
                    "\ufeff" + datapoints_to_csv(mapping.datapoints),
                    content_type="text/csv; charset=utf-8",
                )
                response["Content-Disposition"] = f'attachment; filename="device-{device.pk}-datapoints.csv"'
                return response
            if action == "import_csv":
                upload = request.FILES.get("csv_file")
                if not upload:
                    raise ValidationError("Choose a CSV file to import.")
                if upload.size > 256 * 1024:
                    raise ValidationError("The CSV file must be 256 KB or smaller.")
                try:
                    imported = datapoints_from_csv(upload.read().decode("utf-8-sig"))
                except UnicodeDecodeError as exc:
                    raise ValidationError("The CSV file must use UTF-8 encoding.") from exc
                mapping = save_device_datapoint_map(device=device, team=request.team, datapoints=imported)
                item.connection = device.connection_config
                item.datapoints = mapping.datapoints
                item.state = DeploymentSetupItem.State.TEMPLATE_SELECTED
                item.trust_level = DeploymentSetupItem.Trust.UNVALIDATED
                item.validation_result = {}
                item.save(
                    update_fields=[
                        "connection",
                        "datapoints",
                        "state",
                        "trust_level",
                        "validation_result",
                        "updated_at",
                    ]
                )
                messages.success(
                    request,
                    f"Imported {len(imported)} signals as a draft. Validate them before deployment.",
                )
            elif action == "save":
                raw_datapoints = json.loads(request.POST.get("datapoints_json", "[]"))
                selected_keys = json.loads(request.POST.get("selected_keys_json", "[]"))
                connection = dict(device.connection_config or {})
                connection["slave_id"] = int(request.POST.get("slave_id", 1))
                connection["timeout"] = float(request.POST.get("timeout", 3))
                connection["byteOrder"] = request.POST.get("byte_order", "BIG")
                connection["wordOrder"] = request.POST.get("word_order", "BIG")
                connection["requested_polling_interval"] = float(request.POST.get("polling_interval", 5))
                if connection["byteOrder"] not in {"BIG", "LITTLE"} or connection["wordOrder"] not in {
                    "BIG",
                    "LITTLE",
                }:
                    raise ValidationError("Choose a valid byte and word order.")
                maximum_unit_id = 255 if device.protocol == "modbus_tcp" else 247
                if not 1 <= connection["slave_id"] <= maximum_unit_id:
                    raise ValidationError(f"Unit ID must be between 1 and {maximum_unit_id}.")
                if not 1 <= connection["timeout"] <= 10:
                    raise ValidationError("Timeout must be between 1 and 10 seconds.")
                if not 1 <= connection["requested_polling_interval"] <= 3600:
                    raise ValidationError("Polling interval must be between 1 and 3600 seconds.")
                if device.protocol == "modbus_tcp":
                    import ipaddress

                    host = request.POST.get("host", "").strip()
                    ipaddress.ip_address(host)
                    connection["host"] = host
                    connection["port"] = int(request.POST.get("port", 502))
                    if not 1 <= connection["port"] <= 65535:
                        raise ValidationError("Port must be between 1 and 65535.")
                    device.port = f"{host}:{connection['port']}"
                else:
                    serial_port = request.POST.get("serial_port", "").strip()
                    if not serial_port:
                        raise ValidationError("Select the connected RS485 interface.")
                    connection["serial_port"] = serial_port
                    connection["baudrate"] = int(request.POST.get("baudrate", 9600))
                    connection["parity"] = request.POST.get("parity", "N")
                    connection["stopbits"] = int(request.POST.get("stopbits", 1))
                    if connection["parity"] not in {"N", "E", "O"}:
                        raise ValidationError("Choose a valid parity setting.")
                    device.port = serial_port
                device.connection_config = connection
                mapping = save_device_datapoint_map(
                    device=device, team=request.team, datapoints=raw_datapoints, selected_keys=selected_keys
                )
                device.save(update_fields=["connection_config", "port", "updated_at"])
                item.connection = connection
                item.datapoints = mapping.datapoints
                item.state = DeploymentSetupItem.State.TEMPLATE_SELECTED
                item.trust_level = DeploymentSetupItem.Trust.UNVALIDATED
                item.validation_result = {}
                item.save(
                    update_fields=[
                        "connection",
                        "datapoints",
                        "state",
                        "trust_level",
                        "validation_result",
                        "updated_at",
                    ]
                )
                messages.success(request, "Signal mapping saved. Run a live validation before confirming it.")
            elif action in {"test_connection", "validate"}:
                start_validation(
                    item=item,
                    template=device.template,
                    requested_by=request.user,
                    connection_only=action == "test_connection",
                )
                messages.info(
                    request,
                    "The Gateway is checking the connection."
                    if action == "test_connection"
                    else "The Gateway is reading and decoding the mapped signals.",
                )
            elif action == "confirm":
                identity_spec = device.template.identity_spec or {
                    "source": "customer_confirmed_model",
                    "model": device.template.model_number,
                }
                if identity_spec.get("source") == "customer_confirmed_model":
                    if request.POST.get("confirm_nameplate") != "on":
                        raise ValidationError("Confirm the model against the equipment nameplate.")
                    device.identity_evidence = {
                        "source": "customer_confirmed_model",
                        "model": device.template.model_number,
                        "firmware_scope": identity_spec.get("firmware_scope") or device.template.firmware_scope,
                        "confirmed_at": timezone.now().isoformat(),
                    }
                    device.save(update_fields=["identity_evidence", "updated_at"])
                mapping = confirm_device_datapoint_map(
                    device=device,
                    team=request.team,
                    confirmed_by=request.user,
                )
                item.state = DeploymentSetupItem.State.VALIDATED
                item.trust_level = DeploymentSetupItem.Trust.CUSTOMER_VALIDATED
                item.datapoints = mapping.datapoints
                item.validation_result = mapping.last_validation
                item.save(update_fields=["state", "trust_level", "datapoints", "validation_result", "updated_at"])
                from .models import EquipmentTemplateRequest
                from .template_help import _send_help_email

                for help_request in EquipmentTemplateRequest.objects.filter(
                    team=request.team,
                    delivered_template=device.template,
                    setup_item=item,
                    status=EquipmentTemplateRequest.Status.READY_TO_TEST,
                ):
                    help_request.customer_update = (
                        "Live readings were confirmed on this equipment. "
                        "Novena will review the comparison and close the request."
                    )
                    help_request.save(update_fields=["customer_update", "updated_at"])
                    transaction.on_commit(lambda request_row=help_request: _send_help_email(help_request=request_row))
                append_setup_event(
                    run,
                    "mapping_confirmed",
                    f"The live readings for {device.name} were explicitly confirmed.",
                    item=item,
                    actor=request.user,
                    evidence={"checksum": mapping.confirmed_checksum, "signal_count": len(mapping.datapoints)},
                )
                messages.success(request, "Live readings confirmed. This equipment is ready for deployment.")
            elif action == "deploy":
                from apps.subscriptions.enforcement import get_telemetry_limit_for_team

                from .config_generator import generate_and_push_config
                from .datapoint_maps import selected_datapoints
                from .gateway_config_delivery import gateway_supports_guided_setup

                if mapping.status != DeviceDatapointMap.Status.CONFIRMED or not mapping.confirmed_checksum:
                    raise ValidationError("Confirm this exact tested map before deployment.")
                if mapping.confirmed_checksum != mapping_checksum(device, selected_datapoints(mapping)):
                    raise ValidationError("The map changed after confirmation. Test it again.")
                if len(selected_datapoints(mapping)) > get_telemetry_limit_for_team(request.team):
                    raise ValidationError("The selected map exceeds the current allowance.")
                if not gateway_supports_guided_setup(device.gateway):
                    raise ValidationError("The Gateway must support secure Guided Setup deployment.")
                if not generate_and_push_config(device.gateway, setup_run=run):
                    raise ValidationError("No confirmed Gateway configuration was available.")
                messages.success(request, "Confirmed measurements were queued for the Gateway.")
            elif action == "request_custom":
                from .models import TelemetryUpgradeRequest

                if len(mapping.datapoints) <= 5:
                    raise ValidationError("Add the proposed extra readings to your draft first.")
                TelemetryUpgradeRequest.objects.get_or_create(
                    team=request.team,
                    device=device,
                    desired_count=len(mapping.datapoints),
                    status="requested",
                    defaults={"requested_by": request.user},
                )
                messages.success(request, "Your Custom plan request was saved for Novena staff.")
            elif action == "share_with_novena":
                from .template_sharing import submit_mapping_for_review

                submission = submit_mapping_for_review(
                    device=device,
                    team=request.team,
                    actor=request.user,
                    consent=request.POST.get("share_consent") == "on",
                    source_document_url=request.POST.get("source_document_url", ""),
                )
                messages.success(
                    request,
                    f"Revision {submission.revision.revision_number} sent to Novena for review. "
                    "Your map remains private.",
                )
            elif action == "save_team_map":
                from .team_maps import save_confirmed_team_map

                saved = save_confirmed_team_map(
                    device=device,
                    team=request.team,
                    name=request.POST.get("map_name", ""),
                    manufacturer=request.POST.get("manufacturer", ""),
                    model_number=request.POST.get("model_number", ""),
                    firmware_scope=request.POST.get("firmware_scope", ""),
                    program_scope=request.POST.get("program_scope", ""),
                    source_url=request.POST.get("source_url", ""),
                    configuration_notes=request.POST.get("configuration_notes", ""),
                )
                messages.success(request, f"{saved.name} revision {saved.catalog_revision} is in your team library.")
            elif action == "clone":
                source = get_object_or_404(
                    Device.objects.select_related("template"),
                    pk=request.POST.get("source_device"),
                    team=request.team,
                    protocol=device.protocol,
                    datapoint_map__status=DeviceDatapointMap.Status.CONFIRMED,
                )
                mapping = clone_device_datapoint_map(source_device=source, target_device=device, team=request.team)
                item.connection = device.connection_config
                item.datapoints = mapping.datapoints
                item.state = DeploymentSetupItem.State.TEMPLATE_SELECTED
                item.trust_level = DeploymentSetupItem.Trust.UNVALIDATED
                item.validation_result = {}
                item.save(
                    update_fields=[
                        "connection",
                        "datapoints",
                        "state",
                        "trust_level",
                        "validation_result",
                        "updated_at",
                    ]
                )
                messages.success(request, "Mapping cloned. Validate it against this equipment before confirmation.")
            elif action == "rollback":
                revision = get_object_or_404(
                    DeviceDatapointMapRevision,
                    pk=request.POST.get("revision_id"),
                    team=request.team,
                    mapping=mapping,
                )
                mapping = rollback_device_datapoint_map(
                    device=device,
                    team=request.team,
                    revision=revision,
                )
                item.connection = device.connection_config
                item.datapoints = mapping.datapoints
                item.state = DeploymentSetupItem.State.TEMPLATE_SELECTED
                item.trust_level = DeploymentSetupItem.Trust.UNVALIDATED
                item.validation_result = {}
                item.save(
                    update_fields=[
                        "connection",
                        "datapoints",
                        "state",
                        "trust_level",
                        "validation_result",
                        "updated_at",
                    ]
                )
                append_setup_event(
                    run,
                    "mapping_revision_restored",
                    f"Revision {revision.revision_number} was restored as a draft for {device.name}.",
                    item=item,
                    actor=request.user,
                    evidence={"revision_id": revision.pk, "revision_number": revision.revision_number},
                )
                messages.success(
                    request,
                    f"Revision {revision.revision_number} restored as a draft. Validate it before deployment.",
                )
            else:
                raise ValidationError("Unknown mapping action.")
        except (ValidationError, ValueError, TypeError, json.JSONDecodeError) as exc:
            error_messages = exc.messages if isinstance(exc, ValidationError) and exc.messages else [str(exc)]
            for message in error_messages:
                messages.error(request, message)
        return redirect("web_team:devices:device_datapoint_mapping", team_slug=team_slug, pk=device.pk)

    clone_sources = (
        Device.objects.filter(
            team=request.team,
            protocol=device.protocol,
            template__mapping_strategy="site_defined",
            datapoint_map__status=DeviceDatapointMap.Status.CONFIRMED,
        )
        .exclude(pk=device.pk)
        .order_by("name")
    )
    share_submissions = TemplateShareSubmission.objects.filter(
        team=request.team, revision__mapping=mapping
    ).select_related("revision", "published_template")
    return render(
        request,
        "devices/device_datapoint_mapping.html",
        {
            "device": device,
            "mapping": mapping,
            "setup_item": item,
            "setup_run": run,
            "clone_sources": clone_sources,
            "revisions": mapping.revisions.select_related("validated_by", "confirmed_by").all(),
            "share_submissions": share_submissions,
            "can_share_mapping": (
                mapping.status == DeviceDatapointMap.Status.CONFIRMED
                and device.template.created_by_team_id == request.team.pk
                and device.template.source != "curated"
            ),
            "current_revision_shared": share_submissions.filter(
                revision__confirmed_checksum=mapping.confirmed_checksum
            ).exists(),
            "saved_team_template": DeviceTemplate.objects.filter(
                source_mapping_revision__mapping=mapping,
                source_mapping_revision__confirmed_checksum=mapping.confirmed_checksum,
            ).first()
            if mapping.confirmed_checksum
            else None,
            "connection": device.connection_config or {},
            "optional_points": register_map_to_datapoints(device.template.optional_register_map or {}),
            "telemetry_limit": get_telemetry_limit_for_team(request.team),
        },
    )


class DeviceDeleteView(PermissionRequiredMixin, DeleteView):
    permission_required = "manage_devices"
    model = Device
    template_name = "devices/device_confirm_delete.html"

    def get_success_url(self):
        return reverse_lazy("web_team:devices:device_list", args=[self.request.team.slug])


# HTMX Views


def _resolve_quick_add_gateway_and_site(team, gateway_id, site_id=None, lock_gateway=False):
    gateway_qs = gateways_for_team(team).select_related("site")
    if lock_gateway:
        gateway_qs = gateway_qs.select_for_update()

    gateway = get_object_or_404(gateway_qs, id=gateway_id)
    if site_id:
        site = get_object_or_404(sites_for_team(team), id=site_id)
        if gateway.site_id != site.id:
            raise Http404("Gateway does not belong to the selected site.")
        return gateway, site
    return gateway, gateway.site


def _discovery_entry_for_port(gateway, port):
    for discovered in (gateway.discovery_data or {}).get("devices", []):
        discovered_key = str(discovered.get("interface") or discovered.get("port", ""))
        if discovered_key == str(port):
            return discovered
    return None


@require_permission("manage_devices")
def htmx_device_create(request, team_slug):
    gateway_id = request.GET.get("gateway_id")
    site_id = request.GET.get("site_id")
    port = request.GET.get("port")
    provision = request.GET.get("provision")
    resolve = request.GET.get("resolve")

    gateway, site = _resolve_quick_add_gateway_and_site(request.team, gateway_id, site_id)
    template_qs = visible_templates_for_team(request.team)

    prefill_data = {}
    discovery_entry = None
    suggested_templates = []
    if provision == "true" or resolve == "true":
        discovery_entry = _discovery_entry_for_port(gateway, port)
        if discovery_entry:
            prefill_data["name"] = discovery_entry.get("signature", "New Device")

            if discovery_entry.get("matched_template_id"):
                first_tpl = template_qs.filter(id=discovery_entry["matched_template_id"]).first()
                if first_tpl:
                    suggested_templates.append(first_tpl)

            sig = discovery_entry.get("signature", "").lower()
            if sig and sig != "unknown":
                other_tpls = template_qs.filter(Q(name__icontains=sig) | Q(manufacturer__icontains=sig)).exclude(
                    id__in=[template.id for template in suggested_templates]
                )[: 3 - len(suggested_templates)]
                suggested_templates.extend(other_tpls)

            if suggested_templates:
                prefill_data["template_id"] = suggested_templates[0].id

    if request.method == "POST":
        name = request.POST.get("name")
        template_id = request.POST.get("template_id")

        with transaction.atomic():
            gateway, site = _resolve_quick_add_gateway_and_site(request.team, gateway_id, site_id, lock_gateway=True)
            if provision == "true" or resolve == "true":
                discovery_entry = _discovery_entry_for_port(gateway, port)
            template = get_object_or_404(visible_templates_for_team(request.team), id=template_id)

            disc_meta = {}
            if discovery_entry:
                disc_meta = {
                    "interface": discovery_entry.get("interface"),
                    "connection": discovery_entry.get("connection"),
                    "slave_id": discovery_entry.get("slave_id"),
                    "baud_rate": discovery_entry.get("baud_rate"),
                    "signature": discovery_entry.get("signature"),
                    "identification": discovery_entry.get("identification"),
                }

            replacement = None
            if resolve == "true":
                replacement = Device.objects.filter(
                    team=request.team,
                    site=site,
                    gateway=gateway,
                    port=port,
                ).first()

            if not replacement:
                from apps.subscriptions.enforcement import can_add_device, get_device_limit_for_team

                if not can_add_device(request.team):
                    limit = get_device_limit_for_team(request.team)
                    count = Device.objects.filter(team=request.team).count()
                    return render(
                        request,
                        "devices/upgrade_required.html",
                        {"limit": limit, "count": count},
                    )

            if replacement:
                replacement.delete()

            from .deployment_setup import connection_from_candidate

            connection_config = connection_from_candidate(discovery_entry) if discovery_entry else {}
            device = Device.objects.create(
                team=request.team,
                site=site,
                gateway=gateway,
                port=port,
                name=name,
                template=template,
                device_type=template.device_type,
                protocol=template.protocol,
                connection_config=connection_config,
                discovery_meta=disc_meta,
            )

            from apps.events.services import log_event

            log_event(
                category="audit",
                message=f"Created device {device.name} via Intelligent Port Grid.",
                team=request.team,
                device=device,
                site=device.site,
                user=request.user,
            )
            from .datapoint_maps import ensure_device_datapoint_map

            ensure_device_datapoint_map(device)

        response = HttpResponse(status=204)
        response["HX-Redirect"] = reverse(
            "web_team:devices:device_datapoint_mapping",
            args=[request.team.slug, device.pk],
        )
        return response

    templates = template_qs.order_by("-is_verified", "-usage_count")[:10]
    context = {
        "templates": templates,
        "suggested_templates": suggested_templates,
        "gateway": gateway,
        "gateway_id": gateway.id,
        "site_id": site.id,
        "port": port,
        "prefill": prefill_data,
        "resolve": resolve,
    }
    return render(request, "devices/partials/device_quick_add_form.html", context)


@require_permission("view_devices")
def template_library_search(request, team_slug):
    from django.db.models import Case, IntegerField, Value, When

    from .models import SavedDeviceTemplate

    query = request.GET.get("q", "").strip()[:100]
    candidate_index = request.GET.get("candidate_index", "")
    guided_setup = request.GET.get("context") == "guided_setup"
    if not re.fullmatch(r"(?:\d+|saved-\d+)", candidate_index):
        candidate_index = ""
    protocol = request.GET.get("protocol", "")
    if protocol not in dict(DeviceTemplate.PROTOCOL_CHOICES):
        protocol = ""
    templates = visible_templates_for_team(request.team).filter(
        Q(name__icontains=query)
        | Q(manufacturer__icontains=query)
        | Q(model_number__icontains=query)
        | Q(model_aliases__icontains=query)
        | Q(device_type__icontains=query)
        | Q(protocol__icontains=query)
        | Q(category__icontains=query)
    )
    if guided_setup and protocol:
        templates = templates.filter(protocol=protocol)
    template_count = templates.count()
    saved_ids = set(SavedDeviceTemplate.objects.filter(team=request.team).values_list("template_id", flat=True))
    templates = templates.annotate(
        saved_rank=Case(When(pk__in=saved_ids, then=Value(0)), default=Value(1), output_field=IntegerField())
    ).order_by("saved_rank", "-is_verified", "created_by_team_id", "name")[:10]
    template_name = (
        "onboarding/partials/template_search_results.html"
        if guided_setup
        else "devices/partials/template_search_results.html"
    )
    return render(
        request,
        template_name,
        {
            "templates": templates,
            "saved_template_ids": saved_ids,
            "template_count": template_count,
            "candidate_index": candidate_index,
            "query": query,
        },
    )


@require_permission("manage_devices")
@require_POST
def gateway_discovery_api(request, team_slug):
    """
    API for the Edge Gateway to report discovered devices.
    Expected payload:
    {
        "serial_number": "NF-xxx",
        "discovered_devices": [
            {"port": 1, "protocol": "modbus", "slave_id": 5, "signature": "Eastron-SDM630"},
            ...
        ]
    }
    """
    if request.method != "POST":
        return HttpResponse("Method not allowed", status=405)

    try:
        data = json.loads(request.body)
        serial = data.get("serial_number")
        discovered = data.get("discovered_devices", [])

        gateway = Gateway.objects.get(
            team=request.team,
            serial_number=serial,
            inventory_record__status="claimed",
        )
        if gateway.lifecycle_status in {"release_pending", "released"}:
            return JsonResponse({"error": "This Gateway is being securely released."}, status=409)
        from .discovery_matching import enrich_discovered_device

        discovered = [enrich_discovered_device(device, team=request.team) for device in discovered]

        # Store for the UI to display
        gateway.discovery_data = {"last_discovered_at": str(timezone.now()), "devices": discovered}
        gateway.save()

        from apps.events.services import log_event

        log_event(
            category="infrastructure",
            message=f"Gateway {gateway.serial_number} discovered {len(discovered)} new devices.",
            team=gateway.team,
            site=gateway.site,
            metadata={"discovered_count": len(discovered), "serial": serial},
        )

        return HttpResponse(
            json.dumps({"status": "ok", "message": "Discovery report received"}), content_type="application/json"
        )
    except Gateway.DoesNotExist:
        return HttpResponse("Gateway not found", status=404)
    except Exception as e:
        return HttpResponse(str(e), status=400)


@require_permission("manage_devices")
@require_POST
def ai_template_generate(request, team_slug):
    manufacturer = request.POST.get("manufacturer", "").strip()
    model_number = request.POST.get("model_number", "").strip()
    doc_url = request.POST.get("doc_url", "").strip() or None
    documentation_file = request.FILES.get("documentation_file")

    if not manufacturer or not model_number:
        return render(
            request,
            "devices/partials/ai_template_result.html",
            {"status": "error", "error": "Both Manufacturer and Model Number are required."},
        )

    # Check for existing template first (case-insensitive)
    existing = (
        visible_templates_for_team(request.team)
        .filter(
            manufacturer__iexact=manufacturer,
            model_number__iexact=model_number,
        )
        .first()
    )
    if existing:
        return render(
            request, "devices/partials/ai_template_result.html", {"status": "found_existing", "template": existing}
        )

    # Kick off async task
    task_id = str(uuid.uuid4())
    doc_storage_path = None
    if documentation_file:
        invalid_pdf = (
            not documentation_file.name.lower().endswith(".pdf")
            or documentation_file.size > 10 * 1024 * 1024
            or documentation_file.content_type not in {"application/pdf", "application/x-pdf"}
        )
        signature = documentation_file.read(5)
        documentation_file.seek(0)
        if invalid_pdf or signature != b"%PDF-":
            return render(
                request,
                "devices/partials/ai_template_result.html",
                {
                    "status": "error",
                    "error": "Equipment documentation must be a valid PDF no larger than 10 MB.",
                },
            )
        doc_storage_path = default_storage.save(
            f"equipment-ai-drafts/{request.team.pk}/{task_id}.pdf",
            documentation_file,
        )
    # Initialize cache status to processing
    cache.set(f"ai_template:{task_id}", {"status": "processing"}, timeout=300)
    try:
        generate_template_ai_task.delay(
            task_id,
            manufacturer,
            model_number,
            doc_url=doc_url,
            doc_storage_path=doc_storage_path,
        )
    except Exception:
        if doc_storage_path:
            default_storage.delete(doc_storage_path)
        cache.delete(f"ai_template:{task_id}")
        return render(
            request,
            "devices/partials/ai_template_result.html",
            {
                "status": "error",
                "error": "Novena could not queue the documentation review. Please retry.",
            },
        )
    return render(request, "devices/partials/ai_template_loading.html", {"task_id": task_id})


@require_permission("manage_devices")
def ai_template_status(request, team_slug, task_id):
    result = cache.get(f"ai_template:{task_id}")
    if not result or result.get("status") == "processing":
        # HTMX will poll this again
        return render(request, "devices/partials/ai_template_loading.html", {"task_id": task_id})
    elif result.get("status") == "complete":
        return render(
            request,
            "devices/partials/ai_template_result.html",
            {"status": "draft", "draft": result["draft"], "task_id": task_id},
        )
    else:
        return render(
            request,
            "devices/partials/ai_template_result.html",
            {"status": "error", "error": result.get("error", "AI template generation failed or timed out.")},
        )


@require_permission("manage_devices")
@require_POST
def ai_template_approve(request, team_slug):
    task_id = request.POST.get("task_id")
    result = cache.get(f"ai_template:{task_id}")
    if not result or result.get("status") != "complete" or "draft" not in result:
        return render(
            request,
            "devices/partials/ai_template_result.html",
            {"status": "error", "error": "Template draft expired or not found. Please try generating again."},
        )

    try:
        # Get team context from request
        team = getattr(request, "team", None)
        template = save_approved_template(result["draft"], team=team)

        # Clear cache
        cache.delete(f"ai_template:{task_id}")

        return render(request, "devices/partials/ai_template_result.html", {"status": "approved", "template": template})
    except Exception as e:
        logger.exception("Failed to save approved template")
        return render(
            request,
            "devices/partials/ai_template_result.html",
            {"status": "error", "error": f"Failed to save template: {e}"},
        )


@require_permission("send_critical_commands")
@require_POST
def gateway_ota_update(request, team_slug, pk):
    """Trigger an OTA Firmware update on the gateway."""
    from .models import FirmwareRelease
    from .ota_signing import ensure_release_signed
    from .remote_control import CommandDenied, request_remote_command

    gateway = Gateway.objects.get(pk=pk, team=request.team)
    version = request.POST.get("version")

    release = FirmwareRelease.objects.filter(version=version, is_active=True).first()
    if not release:
        return JsonResponse({"error": "Firmware release not found."}, status=404)

    url = request.build_absolute_uri(release.file.url)
    try:
        release = ensure_release_signed(release, url)
    except ValidationError as e:
        message = "; ".join(e.messages) if hasattr(e, "messages") else str(e)
        return JsonResponse({"error": f"Firmware release is not signed: {message}"}, status=400)

    params = {
        "manifest": release.manifest,
        "signature": release.signature,
    }

    try:
        command = request_remote_command(
            gateway=gateway,
            operation="update_firmware",
            requested_by=request.user,
            params=params,
            reason=request.POST.get("reason", f"Install signed firmware {release.version}"),
        )
    except CommandDenied as exc:
        return JsonResponse({"error": str(exc), "code": exc.code}, status=400)

    return JsonResponse({"command_id": str(command.pk), "version": release.version, "status": command.status})
