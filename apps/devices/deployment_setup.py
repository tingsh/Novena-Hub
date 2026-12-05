"""Durable guided equipment setup orchestration."""

from __future__ import annotations

import ipaddress
import re
from datetime import UTC, timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from apps.dashboard.services import generate_default_dashboard

from .config_generator import normalized_datapoints
from .datapoint_maps import (
    datapoints_for_device,
    device_requires_mapping,
    mapping_checksum,
    record_device_datapoint_validation,
)
from .models import (
    CommandOutbox,
    DeploymentSetupEvent,
    DeploymentSetupItem,
    DeploymentSetupRun,
    Gateway,
    RemoteCommand,
    RpcCommand,
)

TERMINAL_RUN_STATES = {
    DeploymentSetupRun.State.COMPLETED,
    DeploymentSetupRun.State.COMPLETED_ATTENTION,
    DeploymentSetupRun.State.FAILED,
    DeploymentSetupRun.State.CANCELLED,
}
SENSITIVE_EVIDENCE_KEYS = {
    "access_token",
    "api_key",
    "client_secret",
    "credential",
    "credentials",
    "password",
    "private_key",
    "secret",
    "token",
}
DISCOVERY_REPORT_STALE_AFTER = timedelta(minutes=3)
DISCOVERY_MIN_VISIBLE_DURATION = timedelta(seconds=5)
COMMISSIONING_IDENTITY_KEY = "__novena_commissioning_identity__"


def _identity_validation_point(identity_spec):
    """Use the Gateway's existing generic read for an OEM commissioning ID."""
    if identity_spec.get("source") != "oem_register":
        return None
    return {
        "key": COMMISSIONING_IDENTITY_KEY,
        "label": "OEM device identity",
        "address": int(identity_spec["address"]),
        "functionCode": int(identity_spec.get("function_code", 3)),
        "objectsCount": 1,
        "data_type": "uint16",
        "scale": 1,
        "offset": 0,
        "unit": "",
    }


def _separate_identity_validation(result, identity_spec):
    """Compare a one-off OEM read in Hub and exclude it from telemetry results."""
    if identity_spec.get("source") != "oem_register":
        return result
    result = dict(result)
    signals = list(result.get("signals") or [])
    identity_signals = [signal for signal in signals if signal.get("key") == COMMISSIONING_IDENTITY_KEY]
    result["signals"] = [signal for signal in signals if signal.get("key") != COMMISSIONING_IDENTITY_KEY]
    signal = identity_signals[0] if len(identity_signals) == 1 else {}
    expected = int(identity_spec["expected_value"])
    observed = signal.get("decoded_value", signal.get("value"))
    readable = signal.get("status") in {"success", "warning"}
    matched = readable and observed == expected
    identity = {
        "source": "oem_register",
        "model": identity_spec.get("model", ""),
        "address": int(identity_spec["address"]),
        "register_number": identity_spec.get("register_number"),
        "expected_value": expected,
        "observed_value": observed if readable else None,
        "raw_value": signal.get("raw_value", signal.get("sample")),
        "status": "matched" if matched else ("mismatch" if readable else "failed"),
    }
    if not matched:
        identity["error_message"] = (
            f"Product ID {observed} does not match the expected value {expected}."
            if readable
            else signal.get("error_message") or "Product ID was not readable."
        )
        result["status"] = "failed"
        result["message"] = identity["error_message"]
    result["identity"] = identity
    return result


def _report_received_at(report: dict):
    for key in ("received_at", "last_discovered_at"):
        raw = report.get(key)
        if not raw:
            continue
        parsed = parse_datetime(str(raw))
        if parsed is None:
            continue
        if timezone.is_naive(parsed):
            parsed = timezone.make_aware(parsed, UTC)
        return parsed
    return None


def discovery_report_is_stale(report: dict) -> bool:
    received_at = _report_received_at(report)
    return bool(received_at and timezone.now() - received_at > DISCOVERY_REPORT_STALE_AFTER)


def _parse_discovery_timestamp(value):
    if not value:
        return None
    parsed = parse_datetime(str(value))
    if parsed is None:
        return None
    if timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed, UTC)
    return parsed


def _discovery_phase_label(report: dict) -> str:
    phase = str(report.get("phase") or "")
    return {
        "enumerating_interfaces": "Finding field-side Ethernet and Modbus RTU ports",
        "scanning_serial": "Checking Modbus RTU serial ports",
        "scanning_ethernet": "Checking wired Ethernet for Modbus TCP equipment",
        "timed_out": "Scan timed out before all field ports responded",
        "complete": "Field-port scan complete",
        "cancelled": "Scan cancelled",
    }.get(phase, "Preparing the field-port scan")


def redact_support_evidence(value):
    """Remove credentials while retaining diagnostic structure."""
    if isinstance(value, dict):
        return {
            key: ("[redacted]" if str(key).lower() in SENSITIVE_EVIDENCE_KEYS else redact_support_evidence(item))
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact_support_evidence(item) for item in value]
    if isinstance(value, str):
        return re.sub(
            r"(?i)\b(password|token|secret|access_token)\s*[:=]\s*[^\s,;]+",
            r"\1=[redacted]",
            value,
        )
    return value


def customer_safe_error(error: str, *, target: str = "") -> str:
    normalized = str(error or "").lower()
    if "timed out" in normalized or "timeout" in normalized:
        return (
            f"The Gateway cannot reach {target}. Check its address, network route, and Modbus port."
            if target
            else "The Gateway could not reach the equipment in time. Check its address, wiring, and power."
        )
    if "connection refused" in normalized or "refused" in normalized:
        return (
            "The equipment address is reachable, but it is not accepting a connection. "
            "Check its communication settings."
        )
    if "serial interface" in normalized or "no such file" in normalized:
        return "The selected RS485 interface is not available. Check the adapter and wiring, then retry."
    if "permission" in normalized:
        return "The Gateway cannot access the selected equipment interface. Check its installation permissions."
    if (
        "issued in the future" in normalized
        or "trusted clock" in normalized
        or "trusted window" in normalized
        or "timestamp" in normalized
        or "clock" in normalized
    ):
        return "The Gateway clock is out of sync with Novena Hub. Synchronize the Gateway clock, then retry the scan."
    if "stale" in normalized or "expired" in normalized:
        return "This setup request is no longer current. Retry to create a fresh request."
    return "Novena could not complete this setup step. Review the connection details and retry."


def confidence_label(score: int) -> str:
    if score >= 80:
        return "High confidence"
    if score >= 45:
        return "Possible match"
    return "Needs setup"


def confidence_explanation(discovery: dict) -> str:
    reasons = discovery.get("matched_template_reasons") or []
    labels = {
        "protocol": "the communication protocol matches",
        "manufacturer": "the manufacturer matches",
        "manufacturer hint": "a known manufacturer name matches",
        "model": "the exact model matches",
        "model hint": "the model resembles a known template",
        "signature": "the equipment identity matches",
        "signature hint": "a known equipment signature matches",
    }
    readable = [labels.get(reason, str(reason)) for reason in reasons]
    if not readable:
        return "Novena could not confirm enough identity details to apply a template automatically."
    return "Suggested because " + ", ".join(readable) + "."


def trust_level_for_template(template) -> str:
    if template.is_verified:
        return DeploymentSetupItem.Trust.NOVENA_VERIFIED
    if template.source == "ai_generated":
        return DeploymentSetupItem.Trust.AI_DRAFT
    if template.source == "user_created":
        return DeploymentSetupItem.Trust.UNVALIDATED
    return DeploymentSetupItem.Trust.UNVALIDATED


def connection_from_candidate(candidate: dict) -> dict:
    interface = str(candidate.get("interface") or candidate.get("port") or "")
    protocol = candidate.get("connection") or candidate.get("protocol")
    connection = {
        "slave_id": int(candidate.get("slave_id") or 1),
        "timeout": 3,
    }
    if protocol == "modbus_tcp":
        explicit_host = str(candidate.get("host") or "").strip()
        explicit_port = candidate.get("port")
        host, separator, raw_port = interface.rpartition(":")
        connection.update(
            {
                "host": explicit_host or (host if separator else interface),
                "port": (
                    int(explicit_port)
                    if str(explicit_port or "").isdigit()
                    else int(raw_port)
                    if separator and raw_port.isdigit()
                    else 502
                ),
            }
        )
    elif protocol == "modbus_rtu":
        connection.update(
            {
                "serial_port": interface,
                "baudrate": int(candidate.get("baud_rate") or 9600),
                "parity": candidate.get("parity") or "N",
                "stopbits": int(candidate.get("stopbits") or 1),
            }
        )
    return connection


def equipment_candidate_key(candidate: dict, connection: dict | None = None) -> str:
    """Return a normalized endpoint identity that remains stable when scan order changes."""
    candidate = candidate or {}
    connection = connection or connection_from_candidate(candidate)
    protocol = str(candidate.get("connection") or candidate.get("protocol") or "unknown").strip().lower()
    interface = str(candidate.get("interface") or candidate.get("port") or "").strip()

    if protocol == "modbus_tcp":
        host = str(connection.get("host") or candidate.get("host") or "").strip()
        port = connection.get("port") or candidate.get("port") or 502
        if not host:
            parsed_host, separator, raw_port = interface.rpartition(":")
            host = parsed_host if separator else interface
            if separator and raw_port.isdigit():
                port = raw_port
        try:
            host = str(ipaddress.ip_address(host))
        except ValueError:
            host = host.lower()
        try:
            port = int(port)
        except (TypeError, ValueError):
            port = 502
        return f"modbus_tcp|{host}|{port}" if host else ""

    if protocol == "modbus_rtu":
        serial_port = str(connection.get("serial_port") or interface).strip().lower()
        try:
            unit_id = int(connection.get("slave_id") or candidate.get("slave_id") or 1)
        except (TypeError, ValueError):
            unit_id = 1
        return f"modbus_rtu|{serial_port}|{unit_id}" if serial_port else ""

    return f"{protocol}|{interface.lower()}" if interface else ""


@transaction.atomic
def append_setup_event(
    run: DeploymentSetupRun,
    event_type: str,
    message: str,
    *,
    item: DeploymentSetupItem | None = None,
    evidence: dict | None = None,
    actor=None,
) -> DeploymentSetupEvent:
    locked_run = DeploymentSetupRun.objects.select_for_update().get(pk=run.pk)
    previous = locked_run.events.order_by("-sequence_number").first()
    return DeploymentSetupEvent.objects.create(
        run=locked_run,
        item=item,
        sequence_number=(previous.sequence_number + 1 if previous else 1),
        event_type=event_type,
        message=message,
        evidence=evidence or {},
        actor=actor if getattr(actor, "is_authenticated", False) else None,
    )


@transaction.atomic
def get_or_create_setup_run(*, team, gateway: Gateway, initiated_by=None) -> DeploymentSetupRun:
    active = (
        DeploymentSetupRun.objects.select_for_update()
        .filter(team=team, gateway=gateway)
        .exclude(state__in=TERMINAL_RUN_STATES)
        .order_by("-created_at")
        .first()
    )
    # A failed read-only equipment check is still part of onboarding. Earlier
    # versions marked its run terminal before any configuration was deployed.
    # Resume that run so the customer's saved row remains editable.
    previous = (
        DeploymentSetupRun.objects.select_for_update()
        .filter(team=team, gateway=gateway, state=DeploymentSetupRun.State.FAILED)
        .exclude(pk=active.pk if active else None)
        .order_by("-created_at")
        .first()
    )
    recoverable = (
        previous
        and not previous.configurations.exists()
        and previous.items.filter(state=DeploymentSetupItem.State.NEEDS_ATTENTION).exists()
    )
    empty_new_run = (
        active
        and not active.items.exists()
        and not active.configurations.exists()
        and active.events.count() == 1
        and active.events.filter(event_type="setup_started").exists()
    )
    if recoverable and (not active or empty_new_run):
        if empty_new_run:
            active.state = DeploymentSetupRun.State.CANCELLED
            active.save(update_fields=["state", "updated_at"])
            append_setup_event(
                active,
                "empty_run_replaced",
                "An empty setup run was replaced by the earlier equipment review.",
            )
        previous.state = DeploymentSetupRun.State.CONFIGURING
        previous.current_step = "equipment"
        previous.completed_at = None
        previous.save(update_fields=["state", "current_step", "completed_at", "updated_at"])
        return previous
    if active:
        return active
    run = DeploymentSetupRun.objects.create(
        team=team,
        site=gateway.site,
        gateway=gateway,
        state=DeploymentSetupRun.State.GATEWAY_CHECK,
        current_step="gateway",
        initiated_by=initiated_by if getattr(initiated_by, "is_authenticated", False) else None,
    )
    append_setup_event(
        run,
        "setup_started",
        "Guided Setup started.",
        actor=initiated_by,
        evidence={"gateway_serial": gateway.serial_number},
    )
    return run


def gateway_readiness(gateway: Gateway) -> dict:
    freshness = gateway.freshness
    clock_ready = bool(gateway.remote_control_clock_ready)
    capability_ready = clock_ready and "guided_setup_v1" in set(gateway.gateway_capabilities or [])
    interface_diagnostics = gateway.interface_diagnostics or {}
    selected_uplink = interface_diagnostics.get(gateway.active_interface, {})
    uplink_ready = selected_uplink.get("role") == "uplink" and selected_uplink.get("status") == "up"
    checks = [
        {
            "key": "gateway_online",
            "label": "Gateway online",
            "status": "pass" if freshness.status == "live" else "fail",
            "message": freshness.display,
            "action": "Check power, Ethernet or Wi-Fi, then retry.",
            "blocking": True,
        },
        {
            "key": "mqtt_connected",
            "label": "Secure cloud connection",
            "status": "pass" if gateway.mqtt_connected else "fail",
            "message": (
                "Secure cloud connection established."
                if gateway.mqtt_connected
                else "The Gateway is not connected to the Novena service."
            ),
            "action": "Check the site internet connection and ask IT to allow secure Novena traffic.",
            "blocking": True,
        },
        {
            "key": "tls",
            "label": "Connection security",
            "status": "pass" if gateway.tls_ok is True else "fail" if gateway.tls_ok is False else "warning",
            "message": (
                "Secure connection verified."
                if gateway.tls_ok is True
                else "The secure connection could not be verified."
                if gateway.tls_ok is False
                else "The Gateway has not reported its connection security yet."
            ),
            "action": (
                "Keep the Gateway online and contact Novena support if this remains unconfirmed."
                if gateway.tls_ok is None
                else "Contact Novena support to check the Gateway time and secure connection."
            ),
            "blocking": True,
        },
        {
            "key": "clock",
            "label": "Gateway clock",
            "status": "pass" if clock_ready else "fail",
            "message": (
                "Gateway clock is synchronized."
                if clock_ready
                else (
                    "Waiting for the Gateway runtime to report its clock status."
                    if not gateway.firmware_version
                    else "The Gateway is synchronizing its secure clock."
                )
            ),
            "action": (
                "Check that the Gateway service is publishing operational heartbeats."
                if not gateway.firmware_version
                else "Keep the Gateway online. Setup unlocks after time synchronization."
            ),
            "blocking": True,
        },
        {
            "key": "firmware",
            "label": "Gateway software",
            "status": "pass" if gateway.firmware_version else "warning",
            "message": (
                f"Gateway software {gateway.firmware_version} detected."
                if gateway.firmware_version
                else "The Gateway has not reported its software version yet."
            ),
            "action": "Wait for the next heartbeat or restart the Gateway.",
            "blocking": False,
        },
        {
            "key": "guided_setup",
            "label": "Guided setup",
            "status": "pass" if capability_ready else "warning",
            "message": (
                "Secure Guided Setup is available."
                if capability_ready
                else (
                    "Guided Setup will become available after clock synchronization."
                    if not clock_ready
                    else "This Gateway can continue with basic setup, but some guided checks are unavailable."
                )
            ),
            "action": (
                "Wait for secure clock synchronization."
                if not clock_ready
                else "Ask a technician to update the Gateway software before the next commissioning visit."
            ),
            "blocking": False,
        },
        {
            "key": "interfaces",
            "label": "Gateway uplink",
            "status": "pass" if uplink_ready else "warning",
            "message": (
                "The Gateway reports an active network uplink."
                if uplink_ready
                else (
                    "The Gateway has not reported role-aware uplink diagnostics."
                    if not interface_diagnostics
                    else "The Gateway has not reported a healthy network uplink."
                )
            ),
            "action": "Check the Gateway uplink and software version, then rerun readiness checks.",
            "blocking": False,
        },
    ]
    return {
        "status": "blocked" if any(c["blocking"] and c["status"] == "fail" for c in checks) else "ready",
        "checks": checks,
        "technical_evidence": {
            "internet_reachable": gateway.internet_reachable,
            "dns_ok": gateway.dns_ok,
            "broker_tcp_ok": gateway.broker_tcp_ok,
            "tls_ok": gateway.tls_ok,
            "mqtt_connected": gateway.mqtt_connected,
            "interface_diagnostics": gateway.interface_diagnostics,
            "buffered_event_count": gateway.buffered_event_count,
        },
    }


def discovery_scan_state(run: DeploymentSetupRun) -> dict:
    """Return the customer-facing state for the active correlated discovery scan."""
    discovery_meta = (run.summary or {}).get("discovery") or {}
    scan_id = str(discovery_meta.get("active_scan_id") or "")
    if not scan_id:
        locally_cancelled = discovery_meta.get("last_status") == "cancelled"
        return {
            "key": "cancelled" if locally_cancelled else "idle",
            "title": "Ready to scan",
            "message": (
                "The previous scan was stopped. You can retry when the equipment is ready."
                if locally_cancelled
                else "Connect your equipment to the Gateway, then start a scan."
            ),
            "scan_id": "",
            "progress": {"completed": 0, "total": 0},
            "scope_label": "Scanning wired Ethernet and Modbus RTU only",
            "phase_label": "Ready to check field-side ports",
        }

    report = run.gateway.discovery_data or {}
    matching_report = report if str(report.get("scan_id") or "") == scan_id else {}
    status = matching_report.get("status")
    devices = matching_report.get("devices") or []
    skipped_configured = [
        item
        for item in matching_report.get("skipped_configured") or []
        if isinstance(item, dict) and item.get("reason") in {"already_configured", "configured_or_busy"}
    ]
    progress = matching_report.get("progress") or {"completed": 0, "total": 0}
    scope_label = discovery_meta.get("scope_label") or "Scanning wired Ethernet and Modbus RTU only"
    targeted = discovery_meta.get("mode") == "approved_target"
    base = {
        "scan_id": scan_id,
        "progress": progress,
        "interfaces": matching_report.get("interfaces") or [],
        "device_count": len(devices),
        "configured_count": len(skipped_configured),
        "configured_endpoints": [item.get("interface", "") for item in skipped_configured],
        "scope_label": scope_label,
        "phase_label": _discovery_phase_label(matching_report),
    }
    visible_until = _parse_discovery_timestamp(discovery_meta.get("visible_until"))
    now = timezone.now()
    starting_message = (
        "The Gateway is checking only the approved IP address and TCP port."
        if targeted
        else "The Gateway is starting a field-side Ethernet and Modbus RTU scan."
    )
    if visible_until and now < visible_until:
        return {
            **base,
            "key": "scanning",
            "title": "Scanning connected equipment",
            "message": starting_message,
        }
    started_at = _parse_discovery_timestamp(discovery_meta.get("started_at"))
    if started_at and now - started_at < DISCOVERY_MIN_VISIBLE_DURATION:
        return {
            **base,
            "key": "scanning",
            "title": "Scanning connected equipment",
            "message": starting_message,
        }
    if status == "complete":
        if devices:
            qualifier = "new " if skipped_configured else ""
            plural = "s" if len(devices) != 1 else ""
            device_label = f"{len(devices)} {qualifier}device{plural}"
            return {
                **base,
                "key": "found",
                "title": f"Found {device_label}",
                "message": (
                    "The endpoint is reachable. Select a template and confirm its unit ID before validation."
                    if targeted
                    else (
                        f"Select new equipment to configure. {len(skipped_configured)} already configured "
                        f"device{'s were' if len(skipped_configured) != 1 else ' was'} skipped."
                        if skipped_configured
                        else "Select the equipment you want to configure."
                    )
                ),
            }
        if skipped_configured:
            return {
                **base,
                "key": "configured_only",
                "title": "No new equipment found",
                "message": (
                    f"{len(skipped_configured)} already configured device"
                    f"{'s were' if len(skipped_configured) != 1 else ' was'} skipped to avoid "
                    "disturbing existing connections. "
                    "You can review existing equipment below or connect another device and retry the scan."
                ),
            }
        return {
            **base,
            "key": "empty",
            "title": "No devices found",
            "message": (
                "The Gateway could not reach that IP and port. Check the address, route, and simulator port."
                if targeted
                else "Check equipment power and field wiring, then retry or check a known Modbus TCP address below."
            ),
        }
    if status == "cancelled":
        return {
            **base,
            "key": "cancelled",
            "title": "Ready to scan",
            "message": "The previous scan was cancelled. You can retry when the equipment is ready.",
        }
    if status == "error":
        return {
            **base,
            "key": "error",
            "title": "Scan failed",
            "message": customer_safe_error((matching_report.get("errors") or [{}])[0].get("error", "")),
        }
    if status == "running" and (
        discovery_report_is_stale(matching_report)
        or (not _report_received_at(matching_report) and started_at and now - started_at > DISCOVERY_REPORT_STALE_AFTER)
    ):
        return {
            **base,
            "key": "error",
            "title": "Scan timed out",
            "message": (
                "The Gateway stopped reporting scan progress. You can retry the scan, "
                "or check the Gateway logs if this keeps happening."
            ),
        }

    command_id = discovery_meta.get("command_id")
    if command_id:
        command = RemoteCommand.objects.filter(pk=command_id, gateway=run.gateway).first()
        if command and command.status in {
            RemoteCommand.Status.POLICY_DENIED,
            RemoteCommand.Status.REJECTED,
            RemoteCommand.Status.FAILED,
            RemoteCommand.Status.EXPIRED,
            RemoteCommand.Status.TIMED_OUT,
            RemoteCommand.Status.OUTCOME_UNKNOWN,
        }:
            if "already running" in (command.error_message or "").lower():
                return {
                    **base,
                    "key": "scanning",
                    "title": "Gateway is already scanning",
                    "message": (
                        "The Gateway is still checking connected equipment. Results will appear here automatically."
                    ),
                }
            return {
                **base,
                "key": "error",
                "title": "Scan failed",
                "message": customer_safe_error(command.error_message),
            }
        rpc = RpcCommand.objects.filter(remote_command_id=command_id).order_by("-sent_at").first()
        if rpc and rpc.status in {"error", "timeout"}:
            if "already running" in (rpc.error_message or "").lower():
                return {
                    **base,
                    "key": "scanning",
                    "title": "Gateway is already scanning",
                    "message": (
                        "The Gateway is still checking connected equipment. Results will appear here automatically."
                    ),
                }
            return {
                **base,
                "key": "error",
                "title": "Scan failed",
                "message": customer_safe_error(rpc.error_message),
            }
    if not matching_report and started_at and now - started_at > DISCOVERY_REPORT_STALE_AFTER:
        return {
            **base,
            "key": "error",
            "title": "Scan did not start",
            "message": "The Gateway did not confirm this scan. Check its connection, then retry the scan.",
        }
    if status == "running" or (run.state == DeploymentSetupRun.State.DISCOVERING and not status):
        return {
            **base,
            "key": "scanning",
            "title": "Scanning connected equipment",
            "message": (
                "The Gateway is checking only the approved IP address and TCP port."
                if targeted
                else "The Gateway is checking field-side Ethernet and Modbus RTU serial ports."
            ),
        }
    return {
        **base,
        "key": "scanning",
        "title": "Starting equipment scan",
        "message": "The scan request is on its way to the Gateway.",
    }


def create_or_update_candidate_item(
    *,
    run,
    index: int | None,
    candidate: dict,
    existing_item: DeploymentSetupItem | None = None,
    connection_override: dict | None = None,
) -> DeploymentSetupItem:
    score = min(100, max(0, int(candidate.get("matched_template_score") or 0)))
    connection = connection_override if connection_override is not None else connection_from_candidate(candidate)
    candidate_key = equipment_candidate_key(candidate, connection)
    item = existing_item
    if item is not None and (item.run_id != run.pk or item.device_id):
        raise ValueError("The saved equipment draft is no longer available.")
    if item is None and candidate_key:
        item = DeploymentSetupItem.objects.filter(run=run, candidate_key=candidate_key).first()
    if item is None and index is not None:
        legacy_items = DeploymentSetupItem.objects.filter(
            run=run,
            discovery_index=index,
            device__isnull=True,
            candidate_key="",
        )
        item = next(
            (
                legacy
                for legacy in legacy_items
                if not equipment_candidate_key(legacy.candidate_data, legacy.connection)
                or equipment_candidate_key(legacy.candidate_data, legacy.connection) == candidate_key
            ),
            None,
        )
    if item is None:
        item = DeploymentSetupItem(run=run, team=run.team)
    if (
        candidate_key
        and DeploymentSetupItem.objects.filter(run=run, candidate_key=candidate_key).exclude(pk=item.pk).exists()
    ):
        raise ValueError("Another saved equipment row already uses this connection.")
    item.discovery_index = index
    item.candidate_key = candidate_key
    item.candidate_data = candidate
    item.confidence_score = score
    item.confidence_explanation = confidence_explanation(candidate)
    item.connection = connection
    item.removed_at = None
    item.save()
    return item


def start_validation(*, item: DeploymentSetupItem, template, requested_by, connection_only=False):
    from .remote_control import request_remote_command

    item.selected_template = template
    item.trust_level = trust_level_for_template(template)
    item.datapoints = (
        datapoints_for_device(item.device, require_confirmed=False)
        if item.device and device_requires_mapping(item.device)
        else normalized_datapoints(template, team=item.run.team)
    )
    if item.device and device_requires_mapping(item.device) and not connection_only:
        from apps.subscriptions.enforcement import get_telemetry_limit_for_team

        if len(item.datapoints) > get_telemetry_limit_for_team(item.run.team):
            raise ValueError("Selected readings exceed this team's per-device allowance.")
    if not item.datapoints and not connection_only:
        raise ValueError("Add at least one signal before running live validation.")
    identity_spec = template.identity_spec or {}
    identity_point = _identity_validation_point(identity_spec) if not connection_only else None
    if identity_point and len(item.datapoints) >= 20:
        raise ValueError("This OEM identity check leaves room for at most 19 telemetry readings in one live test.")
    validation_points = [
        {
            "key": point["key"],
            "label": point.get("label", ""),
            "address": point["address"],
            "functionCode": point.get("read_function_code", point.get("functionCode", 3)),
            "objectsCount": point.get("objects_count", point.get("objectsCount", 1)),
            "data_type": point["data_type"],
            "scale": point.get("multiplier", point.get("scale", 1)),
            "offset": point["offset"],
            "unit": point["unit"],
            "quality": {"min": point.get("safety_min"), "max": point.get("safety_max")},
            "normal": {"min": point.get("normal_min"), "max": point.get("normal_max")},
        }
        for point in item.datapoints
        if point.get("access") in {"read", "read_only", "read_write"}
    ][:20]
    if identity_point:
        validation_points.append(identity_point)
    item.state = DeploymentSetupItem.State.VALIDATING
    item.validation_result = {"mode": "connection" if connection_only else "datapoints", "status": "pending"}
    item.save()
    if item.device and device_requires_mapping(item.device) and not connection_only:
        mapping = item.device.datapoint_map
        mapping.status = mapping.Status.TESTING
        mapping.save(update_fields=["status", "updated_at"])
    command = request_remote_command(
        gateway=item.run.gateway,
        operation="deployment_validate",
        requested_by=requested_by,
        params={
            "protocol": template.protocol,
            "connection": item.connection,
            "connection_only": connection_only,
            "validation_profile": "site_defined" if template.mapping_strategy == "site_defined" else "fixed",
            "mapping_checksum": mapping_checksum(item.device, item.datapoints) if item.device else "",
            "datapoints": validation_points,
        },
        reason="Validate equipment during Guided Setup",
        ttl_seconds=120,
    )
    item.validation_command = command
    item.save(update_fields=["validation_command", "updated_at"])
    append_setup_event(
        item.run,
        "validation_started",
        f"Checking live signals for {template.name}.",
        item=item,
        actor=requested_by,
        evidence={
            "command_id": str(command.pk),
            "template_id": template.pk,
            "connection_only": connection_only,
        },
    )
    return command


def sync_setup_run(run: DeploymentSetupRun) -> DeploymentSetupRun:
    """Fold asynchronous command/config/telemetry evidence into setup state."""
    run = DeploymentSetupRun.objects.select_related("gateway", "site").get(pk=run.pk)
    preflight = (
        RpcCommand.objects.filter(
            gateway=run.gateway,
            method="deployment_preflight",
            sent_at__gte=run.created_at,
        )
        .order_by("-sent_at")
        .first()
    )
    if preflight and preflight.status in {"success", "error", "timeout"}:
        if preflight.status == "success" and isinstance(preflight.result, dict):
            run.readiness = preflight.result
            run.save(update_fields=["readiness", "updated_at"])
            if not run.events.filter(event_type="gateway_preflight_completed").exists():
                append_setup_event(
                    run,
                    "gateway_preflight_completed",
                    preflight.result.get("message") or "Gateway readiness checks completed.",
                    evidence=redact_support_evidence(preflight.result),
                )
        elif not run.events.filter(event_type="gateway_preflight_failed").exists():
            append_setup_event(
                run,
                "gateway_preflight_failed",
                customer_safe_error(preflight.error_message),
                evidence={"retryable": True},
            )

    discovery = run.gateway.discovery_data or {}
    discovery_status = discovery.get("status")
    discovery_meta = (run.summary or {}).get("discovery") or {}
    active_scan_id = str(discovery_meta.get("active_scan_id") or "")
    report_matches = bool(active_scan_id and str(discovery.get("scan_id") or "") == active_scan_id)
    if (
        run.state == DeploymentSetupRun.State.DISCOVERING
        and report_matches
        and discovery_status
        in {
            "complete",
            "cancelled",
            "error",
        }
    ):
        run.state = DeploymentSetupRun.State.CONFIGURING
        run.current_step = "equipment"
        discovery_meta["last_terminal_scan_id"] = active_scan_id
        discovery_meta["last_status"] = discovery_status
        run.summary = {**(run.summary or {}), "discovery": discovery_meta}
        run.save(update_fields=["state", "current_step", "summary", "updated_at"])
        event_type = {
            "cancelled": "discovery_cancelled",
            "error": "discovery_failed",
        }.get(discovery_status, "discovery_completed")
        if not run.events.filter(event_type=event_type, evidence__scan_id=active_scan_id).exists():
            append_setup_event(
                run,
                event_type,
                (
                    "Equipment discovery was cancelled. Partial results were preserved."
                    if discovery_status == "cancelled"
                    else "Equipment discovery failed. Retry the scan or add equipment manually."
                    if discovery_status == "error"
                    else f"Equipment discovery found {len(discovery.get('devices') or [])} candidate(s)."
                ),
                evidence={
                    "scan_id": active_scan_id,
                    "device_count": len(discovery.get("devices") or []),
                    "error_count": len(discovery.get("errors") or []),
                    "candidate_keys": [
                        equipment_candidate_key(candidate)
                        for candidate in (discovery.get("devices") or [])
                        if equipment_candidate_key(candidate)
                    ],
                },
            )

    latest_config = run.configurations.first()
    if latest_config and latest_config.status == "active":
        # Restore retry items before checking telemetry so a single refresh can
        # confirm data that arrived while the prior revision was rolled back.
        run.items.filter(
            state__in=[
                DeploymentSetupItem.State.QUEUED,
                DeploymentSetupItem.State.FAILED,
                DeploymentSetupItem.State.ROLLED_BACK,
            ],
            device__isnull=False,
        ).update(state=DeploymentSetupItem.State.APPLIED)

    for item in run.items.select_related("device", "selected_template", "validation_command"):
        if item.state == DeploymentSetupItem.State.VALIDATING and item.validation_command_id:
            rpc = RpcCommand.objects.filter(remote_command=item.validation_command).order_by("-sent_at").first()
            if rpc and rpc.status in {"success", "error", "timeout"}:
                if (
                    rpc.status == "error"
                    and CommandOutbox.objects.filter(
                        command_id=item.validation_command_id,
                        status__in={
                            CommandOutbox.Status.PENDING,
                            CommandOutbox.Status.CLAIMED,
                            CommandOutbox.Status.RETRY,
                        },
                    ).exists()
                ):
                    # A local publish failure is still being retried. Do not turn
                    # a transient transport error into a customer-facing failure.
                    continue
                result = rpc.result or {}
                requested_connection_only = item.validation_result.get("mode") == "connection"
                if not requested_connection_only and result.get("mode") != "connection" and item.selected_template:
                    result = _separate_identity_validation(result, item.selected_template.identity_spec or {})
                item.validation_result = {
                    **result,
                    "transport_status": rpc.status,
                    "error": customer_safe_error(
                        rpc.error_message,
                        target=item.device.port if item.device else "",
                    )
                    if rpc.error_message
                    else result.get("error", ""),
                    "technical_error": rpc.error_message,
                }
                connection_only = requested_connection_only or result.get("mode") == "connection"
                if rpc.status == "success" and result.get("status") == "success" and connection_only:
                    item.state = DeploymentSetupItem.State.TEMPLATE_SELECTED
                    message = result.get("message") or "The Gateway reached the equipment connection endpoint."
                    event_type = "connection_test_succeeded"
                elif rpc.status == "success" and result.get("status") == "success":
                    identity = result.get("identity") or {}
                    if item.device and identity.get("status") == "matched":
                        item.device.identity_evidence = {
                            **identity,
                            "firmware_scope": (
                                (item.selected_template.identity_spec or {}).get("firmware_scope")
                                or item.selected_template.firmware_scope
                            )
                            if item.selected_template
                            else "",
                            "confirmed_at": timezone.now().isoformat(),
                        }
                        item.device.save(update_fields=["identity_evidence", "updated_at"])
                    if item.device and device_requires_mapping(item.device):
                        record_device_datapoint_validation(
                            device=item.device,
                            result=item.validation_result,
                            validated_by=item.validation_command.requested_by,
                        )
                        item.state = DeploymentSetupItem.State.AWAITING_CONFIRMATION
                        item.trust_level = DeploymentSetupItem.Trust.UNVALIDATED
                    else:
                        item.state = DeploymentSetupItem.State.AWAITING_CONFIRMATION
                        item.trust_level = DeploymentSetupItem.Trust.UNVALIDATED
                    message = result.get("message") or "Selected live signals were read successfully."
                    event_type = "validation_succeeded"
                    if item.device and not device_requires_mapping(item.device):
                        metadata = dict(item.device.metadata or {})
                        metadata["guided_setup_validation"] = "awaiting_confirmation"
                        item.device.metadata = metadata
                        item.device.save(update_fields=["metadata", "updated_at"])
                else:
                    item.state = DeploymentSetupItem.State.NEEDS_ATTENTION
                    message = (
                        result.get("message") or rpc.error_message or "Novena could not validate the selected signals."
                    )
                    event_type = "validation_failed"
                    if item.device and device_requires_mapping(item.device) and not connection_only:
                        record_device_datapoint_validation(
                            device=item.device,
                            result=item.validation_result,
                            validated_by=item.validation_command.requested_by,
                        )
                    if item.device and not device_requires_mapping(item.device):
                        metadata = dict(item.device.metadata or {})
                        metadata["guided_setup_validation"] = "failed"
                        item.device.metadata = metadata
                        item.device.save(update_fields=["metadata", "updated_at"])
                item.save()
                append_setup_event(run, event_type, message, item=item, evidence=item.validation_result)

        if (
            item.device_id
            and item.device.last_telemetry_at
            and item.state
            in {
                DeploymentSetupItem.State.APPLIED,
            }
        ):
            item.state = DeploymentSetupItem.State.TELEMETRY_CONFIRMED
            item.first_telemetry_at = item.device.last_telemetry_at
            item.save(update_fields=["state", "first_telemetry_at", "updated_at"])
            generate_default_dashboard(item.device)
            append_setup_event(
                run,
                "first_telemetry_received",
                f"Live data arrived from {item.device.name}; its dashboard is ready.",
                item=item,
            )

    if latest_config:
        if latest_config.status in {"queued", "waiting_for_gateway", "published", "accepted"}:
            run.state = DeploymentSetupRun.State.DEPLOYING
            run.current_step = "verify"
            event_type = f"configuration_{latest_config.status}"
            if not run.events.filter(event_type=event_type).exists():
                append_setup_event(
                    run,
                    event_type,
                    {
                        "queued": "Configuration is queued for secure delivery.",
                        "waiting_for_gateway": "The settings are safely queued until the Gateway is online.",
                        "published": "The cloud broker accepted the settings for delivery.",
                        "accepted": "The Gateway accepted and is validating the configuration.",
                    }[latest_config.status],
                    evidence={
                        "request_id": str(latest_config.request_id),
                        "revision": latest_config.revision,
                        "checksum": latest_config.checksum,
                    },
                )
        elif latest_config.status == "active":
            run.state = DeploymentSetupRun.State.VERIFYING
            run.current_step = "verify"
            if not run.events.filter(event_type="configuration_active").exists():
                append_setup_event(
                    run,
                    "configuration_active",
                    "Connectors started; waiting for live equipment communication.",
                    evidence={
                        "request_id": str(latest_config.request_id),
                        "connector_results": latest_config.connector_results,
                    },
                )
            telemetry_deadline = latest_config.acknowledged_at or latest_config.pushed_at
            timeout_seconds = int(getattr(settings, "GUIDED_SETUP_FIRST_TELEMETRY_TIMEOUT_SECONDS", 180))
            if telemetry_deadline and timezone.now() >= telemetry_deadline + timedelta(seconds=timeout_seconds):
                for item in run.items.filter(
                    state=DeploymentSetupItem.State.APPLIED,
                    first_telemetry_at__isnull=True,
                ):
                    item.state = DeploymentSetupItem.State.NEEDS_ATTENTION
                    item.save(update_fields=["state", "updated_at"])
                    if not run.events.filter(
                        event_type="first_telemetry_timeout",
                        item=item,
                    ).exists():
                        append_setup_event(
                            run,
                            "first_telemetry_timeout",
                            f"Live data has not arrived from {item.device.name}; check its connection and retry.",
                            item=item,
                            evidence={"retryable": True},
                        )
        elif latest_config.status == "rolled_back":
            run.items.filter(state__in=[DeploymentSetupItem.State.QUEUED, DeploymentSetupItem.State.APPLIED]).update(
                state=DeploymentSetupItem.State.ROLLED_BACK
            )
            run.state = DeploymentSetupRun.State.FAILED
            if not run.events.filter(event_type="configuration_rolled_back").exists():
                append_setup_event(
                    run,
                    "configuration_rolled_back",
                    "The configuration failed and the Gateway restored its last working configuration.",
                    evidence={
                        "request_id": str(latest_config.request_id),
                        "error_code": latest_config.error_code,
                    },
                )
        elif latest_config.status in {"failed", "timed_out", "superseded"}:
            run.items.filter(state=DeploymentSetupItem.State.QUEUED).update(state=DeploymentSetupItem.State.FAILED)
            run.state = DeploymentSetupRun.State.FAILED
            if not run.events.filter(event_type="configuration_failed").exists():
                append_setup_event(
                    run,
                    "configuration_failed",
                    latest_config.error_message or "The Gateway could not activate this configuration.",
                    evidence={
                        "request_id": str(latest_config.request_id),
                        "error_code": latest_config.error_code,
                    },
                )

    # Drafted and skipped discoveries were never deployed, so they must not keep a
    # successfully deployed subset from completing the onboarding run.
    states = list(run.items.filter(device__isnull=False).values_list("state", flat=True))
    if states and all(state == DeploymentSetupItem.State.TELEMETRY_CONFIRMED for state in states):
        run.state = DeploymentSetupRun.State.COMPLETED
        run.current_step = "go_live"
        run.completed_at = timezone.now()
    elif DeploymentSetupItem.State.TELEMETRY_CONFIRMED in states and any(
        state
        in {
            DeploymentSetupItem.State.NEEDS_ATTENTION,
            DeploymentSetupItem.State.FAILED,
            DeploymentSetupItem.State.ROLLED_BACK,
        }
        for state in states
    ):
        run.state = DeploymentSetupRun.State.COMPLETED_ATTENTION
        run.current_step = "go_live"
        run.completed_at = timezone.now()
    elif (
        latest_config
        and states
        and all(
            state
            in {
                DeploymentSetupItem.State.NEEDS_ATTENTION,
                DeploymentSetupItem.State.FAILED,
                DeploymentSetupItem.State.ROLLED_BACK,
            }
            for state in states
        )
    ):
        run.state = DeploymentSetupRun.State.FAILED
        run.current_step = "verify"
    run.save(update_fields=["state", "current_step", "completed_at", "updated_at"])
    return run


def deployment_progress(run: DeploymentSetupRun) -> list[dict]:
    latest_config = run.configurations.first()
    config_status = latest_config.status if latest_config else ""
    status_order = {
        "": -1,
        "queued": 0,
        "waiting_for_gateway": 0,
        "published": 1,
        "accepted": 2,
        "active": 3,
        "failed": 3,
        "timed_out": 3,
        "superseded": 3,
        "rolled_back": 3,
    }
    level = status_order.get(config_status, -1)
    item_states = set(run.items.values_list("state", flat=True))
    telemetry_ready = DeploymentSetupItem.State.TELEMETRY_CONFIRMED in item_states
    equipment_ready = telemetry_ready
    failed = config_status in {"failed", "timed_out", "superseded", "rolled_back"}

    def state(completed):
        if completed:
            return "complete"
        if failed:
            return "attention"
        return "pending"

    return [
        {"label": "Configuration queued", "status": state(level >= 0)},
        {"label": "Settings published securely", "status": state(level >= 1)},
        {"label": "Configuration validated", "status": state(level >= 3 and not failed)},
        {"label": "Connectors started", "status": state(level >= 3 and not failed)},
        {"label": "Equipment communication established", "status": state(equipment_ready)},
        {"label": "First telemetry received", "status": state(telemetry_ready)},
        {"label": "Dashboard generated", "status": state(telemetry_ready)},
        {"label": "Alerts ready for review", "status": state(level >= 3 and not failed)},
    ]


def verification_progress(run: DeploymentSetupRun) -> list[dict]:
    """Customer-facing milestones for the asynchronous equipment handoff."""
    latest_config = run.configurations.first()
    config_status = latest_config.status if latest_config else ""
    telemetry_ready = run.items.filter(state=DeploymentSetupItem.State.TELEMETRY_CONFIRMED).exists()
    completed = [
        config_status in {"published", "accepted", "active"},
        config_status == "active",
        telemetry_ready,
        run.state == DeploymentSetupRun.State.COMPLETED,
    ]
    needs_attention = run.state in {
        DeploymentSetupRun.State.FAILED,
        DeploymentSetupRun.State.COMPLETED_ATTENTION,
    } or config_status in {"failed", "timed_out", "superseded", "rolled_back"}
    current_step = next((index for index, done in enumerate(completed) if not done), None)
    labels = [
        "Applying configuration",
        "Gateway applied",
        "Live readings received",
        "Monitoring ready",
    ]
    return [
        {
            "label": label,
            "status": (
                "complete"
                if completed[index]
                else "attention"
                if index == current_step and needs_attention
                else "current"
                if index == current_step
                else "pending"
            ),
        }
        for index, label in enumerate(labels)
    ]


def support_bundle(run: DeploymentSetupRun) -> dict:
    run = sync_setup_run(run)
    latest_config = run.configurations.first()
    return {
        "support_reference": str(run.run_id),
        "state": run.state,
        "site": run.site.name,
        "gateway": {
            "name": run.gateway.name,
            "serial_number": run.gateway.serial_number,
            "firmware_version": run.gateway.firmware_version,
            "capabilities": run.gateway.gateway_capabilities,
        },
        "readiness": run.readiness or gateway_readiness(run.gateway),
        "equipment": [
            {
                "name": item.device.name if item.device else item.candidate_data.get("signature"),
                "state": item.state,
                "confidence": item.confidence_score,
                "confidence_explanation": item.confidence_explanation,
                "template": item.selected_template.name if item.selected_template else None,
                "trust": item.trust_level,
                "validation": redact_support_evidence(item.validation_result),
                "first_telemetry_at": item.first_telemetry_at,
            }
            for item in run.items.select_related("device", "selected_template")
        ],
        "configuration": {
            "request_id": str(latest_config.request_id) if latest_config else None,
            "revision": latest_config.revision if latest_config else None,
            "checksum": latest_config.checksum if latest_config else None,
            "status": latest_config.status if latest_config else None,
            "connector_results": redact_support_evidence(latest_config.connector_results) if latest_config else [],
            "rollback_connector_results": redact_support_evidence(latest_config.rollback_connector_results)
            if latest_config
            else [],
            "rollback_performed": latest_config.rollback_performed if latest_config else False,
            "error_code": latest_config.error_code if latest_config else "",
            "error_message": latest_config.error_message if latest_config else "",
            "technical_error": redact_support_evidence(latest_config.technical_error) if latest_config else "",
        },
        "timeline": [
            {
                "sequence": event.sequence_number,
                "type": event.event_type,
                "message": event.message,
                "created_at": event.created_at,
            }
            for event in run.events.all()
        ],
    }
