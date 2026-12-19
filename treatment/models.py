from django.conf import settings
from django.core.validators import RegexValidator
from django.db import models
from django.utils import timezone


class Stage(models.Model):
    name = models.CharField(max_length=60, unique=True)
    position = models.PositiveIntegerField(unique=True)
    controller = models.CharField(
        max_length=80, unique=True, blank=True, null=True,
        validators=[RegexValidator(r"^[A-Za-z0-9_-]+$")],
    )
    last_alive = models.DateTimeField(null=True, editable=False)
    auto_status = models.JSONField(default=dict, editable=False)
    status_at = models.DateTimeField(null=True, editable=False)
    last_ack = models.JSONField(default=dict, editable=False)
    last_completion = models.JSONField(default=dict, editable=False)

    def __str__(self):
        return self.name

    @property
    def online(self):
        if not self.last_alive:
            return False
        age = (timezone.now() - self.last_alive).total_seconds()
        return 0 <= age < settings.MQTT_TIMEOUT

    def save(self, *args, **kwargs):
        if not kwargs.get("update_fields") and self.pk and not Stage.objects.filter(pk=self.pk, controller=self.controller).exists():
            self.last_alive = self.status_at = None
            self.auto_status = self.last_ack = self.last_completion = {}
            self.equipment.all().delete()
        super().save(*args, **kwargs)


class Equipment(models.Model):
    stage = models.ForeignKey(Stage, related_name="equipment", on_delete=models.CASCADE)
    equipment_code = models.CharField(max_length=120)
    equipment_name = models.CharField(max_length=150, blank=True)
    power = models.CharField(max_length=3, blank=True)
    last_started_at = models.DateTimeField(null=True)
    last_stopped_at = models.DateTimeField(null=True)
    status = models.JSONField(default=dict)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ("stage", "equipment_code")


class EquipmentEvent(models.Model):
    stage = models.ForeignKey(Stage, on_delete=models.PROTECT)
    controller = models.CharField(max_length=80)
    equipment_code = models.CharField(max_length=120, db_index=True)
    equipment_name = models.CharField(max_length=150, blank=True, null=True)
    mode = models.CharField(max_length=20, default="AUTO")
    power = models.CharField(max_length=3)
    observed_at = models.DateTimeField(default=timezone.now)
    cycle_id = models.PositiveBigIntegerField(null=True)

    class Meta:
        ordering = ["-observed_at", "-id"]


class Run(models.Model):
    operator = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    started_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    starter = models.ForeignKey(Stage, on_delete=models.PROTECT)
    state = models.CharField(max_length=20, default="QUEUED")
    cycle_id = models.PositiveBigIntegerField(null=True)
    reason = models.CharField(max_length=200, blank=True)
    progress = models.JSONField(default=dict)
    active = models.BooleanField(unique=True, null=True, default=True)

    class Meta:
        permissions = [("start_treatment", "Can start automatic treatment")]


class StageLog(models.Model):
    stage = models.ForeignKey(Stage, on_delete=models.PROTECT)
    controller = models.CharField(max_length=80)
    event = models.CharField(max_length=30)
    cycle_id = models.PositiveBigIntegerField(null=True)
    details = models.JSONField()
    observed_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ["-observed_at", "-id"]
