from time import sleep

from django.db import IntegrityError, transaction
from django.db.models import OuterRef, Prefetch, Subquery
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from mqtt.topics import START_TOPIC
from .models import Equipment, EquipmentEvent, Run, Stage, StageLog
from .process import start_blockers
from .history import process_log
from .serializer import (
    EquipmentEventSerializer,
    LogFilterSerializer,
    ProcessLogFilterSerializer,
    is_recent,
    StartTreatmentSerializer,
    StageLogSerializer,
    StageSerializer,
    power_state,
)


def stages_with_power():
    latest = StageLog.objects.filter(
        stage_id=OuterRef("pk"), controller=OuterRef("controller"), event="POWER_STATUS"
    ).order_by("-observed_at", "-id")
    return Stage.objects.order_by("position").annotate(
        power_status=Subquery(latest.values("details")[:1]),
        power_status_at=Subquery(latest.values("observed_at")[:1]),
    )


class TreatmentStatusView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        stages = list(stages_with_power().prefetch_related("equipment"))
        starter = next((s for s in stages if s.controller == "Controller001"), None)
        issues = start_blockers(starter, Run.objects.filter(active=True).first())
        if not request.user.has_perm("treatment.start_treatment"):
            issues.append("Start permission required")

        results = []
        for stage in stages:
            results.append(
                {
                    "id": stage.pk,
                    "name": stage.name,
                    "controller": stage.controller,
                    "online": stage.online,
                    "last_alive": stage.last_alive,
                    "power_status": stage.power_status,
                    "power_status_at": stage.power_status_at,
                    "power_state": power_state(stage),
                    "auto_status": stage.auto_status,
                    "status_at": stage.status_at,
                    "equipment": [
                        {
                            "equipment_code": item.equipment_code,
                            "equipment_name": item.equipment_name,
                            "power": item.power,
                            "last_started_at": item.last_started_at,
                            "last_stopped_at": item.last_stopped_at,
                            "status": item.status,
                            "updated_at": item.updated_at,
                        }
                        for item in stage.equipment.all()
                    ],
                    "last_ack": stage.last_ack,
                    "last_completion": stage.last_completion,
                }
            )
        return Response(
            {
                "can_start": not issues,
                "blockers": issues,
                "stages": results,
                "latest_run": Run.objects.order_by("-id").values().first(),
            }
        )


class RecoverRunView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        if not request.user.has_perm("treatment.change_run"):
            return Response({"detail": "Run change permission required."}, status=403)
        if request.headers.get("X-Confirmed-Stopped", "").lower() != "true":
            return Response(
                {
                    "detail": "Verify locally that the plant has stopped and set X-Confirmed-Stopped: true."
                },
                status=400,
            )
        with transaction.atomic():
            run = Run.objects.select_for_update().order_by("-pk").first()
            if run is None:
                return Response({"detail": "No run found."}, status=404)
            if not run.active or run.state not in ("RUNNING", "INTERRUPTED"):
                return Response(
                    {
                        "detail": "Only an active RUNNING or INTERRUPTED run can be recovered."
                    },
                    status=409,
                )

            stage = Stage.objects.select_for_update().get(pk=run.starter_id)
            issues = start_blockers(stage)
            if not is_recent(stage.status_at) or stage.status_at <= run.updated_at:
                issues.append(
                    "Wait for a fresh Controller001 AUTO_STATUS after the run update."
                )
            elif (
                stage.auto_status.get("mode") != "AUTO"
                or stage.auto_status.get("auto_state") != "IDLE"
            ):
                issues.append("Controller001 must report AUTO and IDLE.")
            for item in Equipment.objects.exclude(stage=stage):
                if is_recent(item.updated_at) and (
                    item.power == "ON"
                    or item.status.get("state") == "RUNNING"
                    or item.status.get("fault_active")
                ):
                    issues.append(f"Check {item.equipment_code} before recovery.")
            if issues:
                return Response({"blockers": issues}, status=409)

            previous = run.state
            run.progress["recovery"] = {
                "user_id": request.user.pk,
                "previous_state": previous,
                "confirmed_stopped": True,
                "at": timezone.now().isoformat(),
            }
            run.state = "STOPPED"
            run.active = None
            run.save(update_fields=["progress", "state", "active", "updated_at"])
        return Response(
            {
                "run_id": run.pk,
                "cycle_id": run.cycle_id,
                "state": run.state,
                "detail": "Run lock released. No equipment command was sent.",
            }
        )


class StartTreatmentView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        if not request.user.has_perm("treatment.start_treatment"):
            return Response({"detail": "Start permission required"}, status=403)
        serializer = StartTreatmentSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        stage_id = serializer.validated_data["stage_id"]
        try:
            with transaction.atomic():
                starter = get_object_or_404(
                    Stage.objects.select_for_update(), pk=stage_id
                )
                if starter.controller != "Controller001":
                    return Response(
                        {"stage_id": ["Select the stage mapped to Controller001."]},
                        status=400,
                    )
                issues = start_blockers(
                    starter, Run.objects.filter(active=True).first()
                )
                if issues:
                    return Response({"blockers": issues}, status=409)
                run = Run.objects.create(operator=request.user, starter=starter)
        except IntegrityError:
            active_run = Run.objects.filter(active=True).first()
            if not active_run:
                raise
            return Response(
                {"blockers": start_blockers(starter, active_run)}, status=409
            )

        for _ in range(30):
            sleep(0.1)
            run.refresh_from_db()
            if run.state not in ("QUEUED", "PUBLISHING"):
                break

        if run.state == "QUEUED":
            Run.objects.filter(pk=run.pk, state="QUEUED", active=True).update(
                state="BLOCKED",
                active=None,
                reason="MQTT worker did not pick up the command",
            )
            run.refresh_from_db()

        result = {
            "run_id": run.pk,
            "stage_id": run.starter_id,
            "controller": starter.controller,
            "state": run.state,
            "topic": START_TOPIC,
            "command": "ON",
        }
        if run.state in ("BLOCKED", "REJECTED"):
            result["detail"] = run.reason
            return Response(result, status=409 if run.state == "REJECTED" else 503)
        if run.state in ("PUBLISHING", "INTERRUPTED"):
            result["detail"] = (
                run.reason or "Publish outcome unknown. Check run status."
            )
            return Response(result, status=503)
        return Response(result, status=202)


class StageListView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        stages = stages_with_power().prefetch_related(
            Prefetch("equipment", queryset=Equipment.objects.order_by("equipment_code"))
        )
        data = StageSerializer(stages, many=True).data
        for stage in data:
            stage["online_equipment_count"] = (
                stage["equipment_count"] if stage["online"] else 0
            )
        return Response(
            {
                "stage_count": len(data),
                "online_equipment_count": sum(
                    stage["online_equipment_count"] for stage in data
                ),
                "equipment_count": sum(stage["equipment_count"] for stage in data),
                "stages": data,
            }
        )


class StageLogView(APIView):
    permission_classes = [IsAuthenticated]
    model = StageLog
    serializer_class = StageLogSerializer

    def get(self, request, stage_id=None):
        logs = self.model.objects.select_related("stage")
        if stage_id is not None:
            stage = get_object_or_404(Stage, pk=stage_id)
            logs = logs.filter(stage=stage)

        filters = LogFilterSerializer(data=request.query_params)
        filters.is_valid(raise_exception=True)
        if "cycle_id" in filters.validated_data:
            logs = logs.filter(cycle_id=filters.validated_data["cycle_id"])

        paginator = PageNumberPagination()
        paginator.page_size = 50
        page = paginator.paginate_queryset(logs, request)
        serializer = self.serializer_class(page, many=True)
        return paginator.get_paginated_response(serializer.data)


class EquipmentLogView(StageLogView):
    model = EquipmentEvent
    serializer_class = EquipmentEventSerializer


class ProcessLogView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        filters = ProcessLogFilterSerializer(data=request.query_params)
        filters.is_valid(raise_exception=True)
        criteria = dict(filters.validated_data)
        if "run_id" in criteria:
            criteria["pk"] = criteria.pop("run_id")
        runs = Run.objects.filter(cycle_id__isnull=False, **criteria)
        run = runs.order_by("-id").first()
        if not run:
            return Response({"detail": "No matching acknowledged run."}, status=404)
        return Response(process_log(run))
