from collections import defaultdict
from datetime import timedelta

from django.db.models import Q
from django.utils import timezone
from rest_framework.fields import DateTimeField

from mqtt.handlers import is_cycle_completion
from .models import Equipment, EquipmentEvent, Run, Stage, StageLog


def span(start, end):
    timestamp = DateTimeField()
    return {
        "started_at": timestamp.to_representation(start) if start else None,
        "ended_at": timestamp.to_representation(end) if end else None,
        "duration_seconds": round((end - start).total_seconds(), 3) if start and end else None,
    }


def equipment_history(code, name, events, completions, run_start):
    # Each timed device completion represents one operation, including motors
    # that never emit a separate ON/OFF pair. Do not count the same interval twice.
    intervals = []
    for log in completions:
        ms = log.details.get("total_running_ms")
        available_ms = (log.observed_at - run_start).total_seconds() * 1000
        if log.details.get("timing_valid") is True and type(ms) is int and 0 <= ms <= available_ms:
            started = log.observed_at - timedelta(milliseconds=ms)
            # Repeated downstream completions can report the same operation twice.
            if log.cycle_id is None and intervals:
                previous_start, previous_end = intervals[-1]
                if started < previous_end and previous_end - previous_start == log.observed_at - started:
                    continue
            intervals.append((started, log.observed_at))
    start = None
    for event in events:
        if event.power == "ON" and start is None:
            start = event.observed_at
        elif event.power == "OFF" and start:
            if not any(a < event.observed_at and b > start for a, b in intervals):
                intervals.append((start, event.observed_at))
            start = None
    if start and not any(b > start for _, b in intervals):
        intervals.append((start, None))
    intervals.sort(key=lambda pair: pair[0])
    return {
        "equipment_code": code,
        "equipment_name": next((e.equipment_name for e in reversed(events) if e.equipment_name), name),
        "intervals": [span(a, b) for a, b in intervals],
    }


def process_log(run):
    # Cycle IDs may repeat after a controller restart.
    next_run = Run.objects.filter(pk__gt=run.pk).order_by("pk").first()
    until = next_run.started_at if next_run else timezone.now()
    window = dict(observed_at__gte=run.started_at, observed_at__lt=until)
    matching = Q(cycle_id=run.cycle_id)
    # These controllers can keep operating after an interruption until recovery.
    untagged = Q(cycle_id__isnull=True, controller__in=("Controller004", "Controller005"))
    if not run.active:
        untagged &= Q(observed_at__lte=run.updated_at)
    logs = StageLog.objects.filter(
        matching | (untagged & Q(event="COMPLETION")),
        event__in=("ACK", "COMPLETION"), **window,
    ).order_by("observed_at", "id")
    events = EquipmentEvent.objects.filter(
        matching | (untagged & Q(mode="AUTO")), **window,
    ).order_by("observed_at", "id")
    power = defaultdict(list)
    completions = defaultdict(list)
    codes = defaultdict(set)
    start = end = None
    for log in logs:
        data = log.details
        if log.cycle_id is None:
            # Legacy completion messages may omit mode and cycle_id.
            if data.get("cycle_id") is not None or str(data.get("mode", "AUTO")).strip().upper() != "AUTO":
                continue
        if log.event == "ACK" and log.controller == "Controller001" and data.get("accepted") is True and data.get("command") == "ON":
            start = start or log.observed_at
        if log.event != "COMPLETION":
            continue
        if log.controller == "Controller001" and is_cycle_completion(run.cycle_id, data):
            end = end or log.observed_at
        code = data.get("equipment_code") or data.get("asset_id")
        if isinstance(code, str) and code and data.get("event") == "PROCESS_COMPLETED":
            codes[log.stage_id].add(code)
            completions[log.stage_id, code].append(log)
    for event in events:
        codes[event.stage_id].add(event.equipment_code)
        power[event.stage_id, event.equipment_code].append(event)
    names = {(e.stage_id, e.equipment_code): e.equipment_name for e in Equipment.objects.all()}
    stages = []
    for stage in Stage.objects.order_by("position"):
        equipment = []
        for code in sorted(codes[stage.pk]):
            key = stage.pk, code
            equipment.append(equipment_history(
                code, names.get(key), power[key], completions[key], run.started_at,
            ))
        stages.append({"stage_id": stage.pk, "stage_name": stage.name, "equipment": equipment})
    start = start or run.started_at
    result = span(start, end)
    if not end and run.state == "RUNNING":
        result["elapsed_seconds"] = round((until - start).total_seconds(), 3)
    return {"run_id": run.pk, "cycle_id": run.cycle_id, "state": run.state, **result, "stages": stages}
