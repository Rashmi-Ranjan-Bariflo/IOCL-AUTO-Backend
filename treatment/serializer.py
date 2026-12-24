from django.conf import settings
from django.utils import timezone
from rest_framework import serializers

from .models import Equipment, EquipmentEvent, Stage, StageLog


def is_recent(timestamp):
    return timestamp is not None and 0 <= (timezone.now() - timestamp).total_seconds() < settings.MQTT_TIMEOUT


class EquipmentSerializer(serializers.ModelSerializer):
    current_state = serializers.SerializerMethodField()

    online = serializers.BooleanField(source="stage.online", read_only=True)

    def get_current_state(self, item):
        if not item.stage.online or not item.status or not is_recent(item.updated_at):
            return "UNKNOWN"
        status = item.status
        if status.get("fault_active"):
            return "FAULT"
        return status.get("state") or status.get("level") or item.power or "UNKNOWN"

    class Meta:
        model = Equipment
        fields = (
            "id", "stage_id", "equipment_code", "equipment_name", "online", "current_state", "power",
            "last_started_at", "last_stopped_at", "status", "updated_at",
        )


def power_state(stage):
    # Device convention: false means OFF even if the status text says POWER_NORMAL.
    if stage.power_status is None:
        return "UNKNOWN"
    return "NORMAL" if stage.power_status["power_fault"] else "OFF"


class StageSerializer(serializers.ModelSerializer):
    power_status = serializers.JSONField(read_only=True)
    power_status_at = serializers.DateTimeField(read_only=True)
    power_state = serializers.SerializerMethodField()

    def get_power_state(self, stage):
        return power_state(stage)

    equipment = EquipmentSerializer(many=True, read_only=True)
    equipment_count = serializers.IntegerField(source="equipment.count", read_only=True)
    current_state = serializers.SerializerMethodField()

    def get_current_state(self, stage):
        if not stage.controller:
            return "UNMAPPED"
        if not stage.online:
            return "OFFLINE"
        if not is_recent(stage.status_at):
            return "UNKNOWN"
        if stage.auto_status.get("fault_active"):
            return "FAULT"
        return stage.auto_status.get("auto_state") or "UNKNOWN"


    class Meta:
        model = Stage
        fields = (
            "id", "name", "position", "controller", "online", "last_alive",
            "power_state", "power_status", "power_status_at",
            "current_state", "auto_status", "status_at", "equipment_count", "equipment",
        )


class StageLogSerializer(serializers.ModelSerializer):
    stage_name = serializers.CharField(source="stage.name")

    class Meta:
        model = StageLog
        fields = ("id", "stage_id", "stage_name", "controller", "event",
                  "cycle_id", "details", "observed_at")


class EquipmentEventSerializer(serializers.ModelSerializer):
    stage_name = serializers.CharField(source="stage.name")

    class Meta:
        model = EquipmentEvent
        fields = ("id", "stage_id", "stage_name", "controller", "equipment_code", "equipment_name",
                  "mode", "power", "cycle_id", "observed_at")


class LogFilterSerializer(serializers.Serializer):
    cycle_id = serializers.IntegerField(min_value=0, max_value=2**63 - 1, required=False)


class StartTreatmentSerializer(serializers.Serializer):
    stage_id = serializers.IntegerField(min_value=1, max_value=2**63 - 1)


class ProcessLogFilterSerializer(LogFilterSerializer):
    run_id = serializers.IntegerField(min_value=1, max_value=2**63 - 1, required=False)
