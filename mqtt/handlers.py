import json

from django.db import transaction
from django.utils import timezone

from treatment.models import Equipment, EquipmentEvent, Run, Stage, StageLog
from treatment.process import finish

from . import topics


def on_message(client, userdata, message):
    if message.retain or len(message.payload) > 65536:
        return
    parts = message.topic.split("/")
    if len(parts) not in (4, 5):
        return
    controller = parts[2]
    parts[2] = "+"
    topic = message.topic if len(parts) == 5 or message.topic in topics.POWER_TOPICS else "/".join(parts)
    if topic not in topics.SUBSCRIPTION_TOPICS:
        return
    try:
        raw = message.payload.decode().strip()
        if topic == topics.HEARTBEAT and raw in ("ALIVE", "OFFLINE"):
            data = {"status": raw}
        else:
            data = json.loads(raw)
    except (ValueError, RecursionError):
        return
    if isinstance(data, dict):
        record_message(controller, topic, data)


def equipment_code_from(data):
    code = data.get("equipment_code") or data.get("asset_id")
    if (
        isinstance(code, str)
        and code.strip()
        and len(code) <= 120
        and "\x00" not in code
    ):
        return code
    return None


def record_message(controller, topic, data):
    stage = Stage.objects.filter(controller=controller).first()
    if not stage:
        return

    if topic == topics.START_TOPIC:
        # A command is an observation, not confirmation of an equipment change.
        if str(data.get("controller_id", controller)).lower() == controller.lower():
            log_stage(stage, "ASSET_SET", data)
        return

    if topic == topics.HEARTBEAT:
        if str(data.get("controller_id", controller)).lower() != controller.lower():
            return
        heartbeat = data.get("Heartbeat", data.get("heartbeat", data.get("status")))
        stage.last_alive = timezone.now() if heartbeat == "ALIVE" else None
        stage.save(update_fields=["last_alive"])
        return

    if str(data.get("controller_id", "")).lower() != controller.lower():
        return
    if topic in topics.POWER_TOPICS:
        if (
            data.get("event") == "POWER_STATUS"
            and isinstance(data.get("power_fault"), bool)
            and isinstance(data.get("status"), str)
            and data["status"].strip()
        ):
            log_stage(stage, "POWER_STATUS", data)
        return
    if topic == topics.STATUS:
        if data.get("event") in ("ASSET_STATUS", "MOTOR_STATUS"):
            equipment_code = equipment_code_from(data)
            if not equipment_code:
                return
            save_equipment_status(stage, equipment_code, data)
        elif data.get("event") == "AUTO_STATUS":
            # Ignore countdown updates while the same stage state is active.
            fields = ("mode", "cycle_id", "auto_state", "reason", "fault_active")
            if any(stage.auto_status.get(key) != data.get(key) for key in fields):
                log_stage(stage, "AUTO_STATUS", data)
            stage.auto_status = data
            stage.status_at = timezone.now()
            stage.save(update_fields=["auto_status", "status_at"])
        else:
            return
    elif topic == topics.ACK:
        if stage.last_ack != data:
            log_stage(stage, "ACK", data)
        stage.last_ack = data
        stage.save(update_fields=["last_ack"])
    elif topic == topics.COMPLETION:
        code = equipment_code_from(data)
        if code and data.get("event") == "PROCESS_COMPLETED":
            Equipment.objects.get_or_create(stage=stage, equipment_code=code)
        if stage.last_completion != data:
            log_stage(stage, "COMPLETION", data)
        stage.last_completion = data
        stage.save(update_fields=["last_completion"])
    else:
        return

    run = Run.objects.filter(active=True).first()
    if not run or run.state == "INTERRUPTED":
        return
    if data.get("fault_active") is True:
        finish(run, "INTERRUPTED", f"Fault reported by {controller}")
        return

    cycle = data.get("cycle_id")
    if type(cycle) is not int or not 0 <= cycle < 2**63:
        return
    if (
        run.state == "WAITING_ACK"
        and controller == "Controller001"
        and topic == topics.ACK
    ):
        if data.get("command") != "ON":
            return
        if data.get("accepted") is not True:
            finish(run, "REJECTED", "Start rejected by Controller001")
            return
        run.cycle_id = cycle
        run.state = "RUNNING"
        run.save()
        return

    if (
        run.state != "RUNNING"
        or controller != "Controller001"
        or topic != topics.COMPLETION
    ):
        return
    if cycle == run.cycle_id and data.get("event") == "AUTO_CYCLE_FAULT":
        reason = data.get("reason", "Unknown fault")
        finish(run, "INTERRUPTED", f"Controller001: {reason}"[:200])
        return
    stop_on_cycle_completion(run, data)


def is_cycle_completion(cycle_id, data):
    return (
        str(data.get("controller_id", "")).lower() == "controller001"
        and type(data.get("cycle_id")) is int
        and data["cycle_id"] == cycle_id
        and data.get("event") == "AUTO_CYCLE_COMPLETED"
        and data.get("mode") == "AUTO"
        and data.get("auto_state") == "IDLE"
        and data.get("reason") == "CYCLE_COMPLETED"
        and not data.get("fault_active")
    )


def stop_on_cycle_completion(run, data):
    if not is_cycle_completion(run.cycle_id, data):
        return 0
    return Run.objects.filter(
        pk=run.pk,
        state="RUNNING",
        active=True,
        cycle_id=run.cycle_id,
    ).update(
        progress={**run.progress, "Controller001": data},
        state="STOPPED",
        active=None,
        updated_at=timezone.now(),
    )


def reconcile_completed_run(run):
    if run.state != "RUNNING" or run.cycle_id is None:
        return False
    if run.starter.controller != "Controller001" or run.starter.auto_status.get(
        "fault_active"
    ):
        return False
    if not is_cycle_completion(run.cycle_id, run.starter.last_completion):
        return False
    log = StageLog.objects.filter(
        stage_id=run.starter_id,
        controller="Controller001",
        event="COMPLETION",
        cycle_id=run.cycle_id,
        observed_at__gt=run.updated_at,
    ).first()
    return bool(log and stop_on_cycle_completion(run, log.details))


def read_power(data):
    # Use the equipment output first. A level sensor's enabled flag is not power.
    for field in (
        "pump",
        "motor",
        "blower",
        "mixer",
        "valve",
        "power",
        "state",
        "contactor",
    ):
        value = data.get(field)
        if value in ("ON", "OFF"):
            return value
    if data.get("state") == "RUNNING":
        return "ON"
    if data.get("state") in ("STOPPED", "IDLE") and "level" not in data:
        return "OFF"
    return None


@transaction.atomic
def save_equipment_status(stage, equipment_code, data):
    equipment, created = Equipment.objects.select_for_update().get_or_create(
        stage=stage, equipment_code=equipment_code, defaults={"status": data}
    )
    power = read_power(data)
    previous = None if created else equipment.power or read_power(equipment.status)
    equipment.status = data

    if power:
        equipment.power = power
        if power != previous and (previous or power == "ON"):
            observed_at = timezone.now()
            if power == "ON":
                equipment.last_started_at = observed_at
            else:
                equipment.last_stopped_at = observed_at

            cycle = data.get("cycle_id")
            if type(cycle) is not int or not 0 <= cycle < 2**63:
                cycle = None
            mode = data.get("mode", "AUTO")
            if not isinstance(mode, str) or not mode.strip() or len(mode) > 20:
                mode = "UNKNOWN"
            EquipmentEvent.objects.create(
                stage=stage,
                controller=stage.controller,
                equipment_code=equipment_code,
                equipment_name=equipment.equipment_name,
                mode=mode.strip().upper(),
                power=power,
                cycle_id=cycle,
                observed_at=observed_at,
            )
    equipment.save()


def log_stage(stage, event, data):
    cycle = data.get("cycle_id")
    if type(cycle) is not int or not 0 <= cycle < 2**63:
        cycle = None
    StageLog.objects.create(
        stage=stage,
        controller=stage.controller,
        event=event,
        cycle_id=cycle,
        details=data,
    )
