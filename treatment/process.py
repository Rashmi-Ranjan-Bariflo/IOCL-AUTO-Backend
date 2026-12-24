from django.conf import settings
from django.utils import timezone

from .models import Stage

AUTO_RUNNING = "The process is currently running in AUTO mode."


def start_blockers(stage, active_run=None):
    issues = []
    if not stage or stage.controller != "Controller001":
        return issues + ["Controller001 is not mapped"]
    if not stage.online:
        issues.append("Controller001: offline")
    status = stage.auto_status
    fault = status.get("fault_active") or status.get("auto_state") == "FAULT"
    if fault:
        reason = status.get("reason")
        issues.append(
            "Controller001: last reported fault" + (f" ({reason})" if reason else "")
        )
        if (
            reason == "START_ACK_TIMEOUT"
            and stage.last_ack.get("event") == "HANDOFF_REJECTED"
            and stage.last_ack.get("cycle_id") == status.get("cycle_id")
            and stage.last_ack.get("reason") == reason
        ):
            daf = Stage.objects.filter(controller="Controller005").first()
            if daf is None or not daf.online:
                issues.append(
                    "Handoff rejected. Check DAF Tank (Controller005): no fresh heartbeat."
                )
        if (
            not stage.status_at
            or not 0
            <= (timezone.now() - stage.status_at).total_seconds()
            < settings.MQTT_TIMEOUT
        ):
            issues.append("Waiting for a fresh Controller001 AUTO_STATUS.")
    if active_run and active_run.state == "INTERRUPTED":
        issues.append("The previous run was interrupted. Check the plant locally.")
    elif active_run and active_run.state != "RUNNING":
        issues.append("A start request is already pending.")
    elif status.get("mode", "AUTO") != "AUTO":
        issues.append("Controller001 is not in AUTO mode.")
    elif (
        active_run
        and status.get("reason") == "CYCLE_COMPLETED"
        and status.get("cycle_id") == active_run.cycle_id
    ):
        issues.append(
            "The controller reports cycle completion, but the run is still open."
        )
    elif (
        not fault
        and stage.online
        and (active_run or status.get("auto_state", "IDLE") != "IDLE")
    ):
        issues.append(AUTO_RUNNING)
    for item in stage.equipment.all():
        if (
            item.status.get("fault_active")
            or item.status.get("state") == "RUNNING"
            or item.power == "ON"
        ):
            issues.append(f"Controller001: check {item.equipment_code}")
    return issues


def finish(run, state, reason=""):
    # A delayed worker update must never reopen a run closed by an operator.
    type(run).objects.filter(pk=run.pk, active=True).update(
        state=state,
        reason=reason,
        active=True if state == "INTERRUPTED" else None,
        updated_at=timezone.now(),
    )
