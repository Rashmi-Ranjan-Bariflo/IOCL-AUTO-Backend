from django import forms
from django.contrib import admin, messages
from django.contrib.admin.actions import delete_selected as django_delete_selected
from django.db.models import OuterRef, Subquery
from django.template.loader import render_to_string
from django.utils import timezone

from .history import process_log

from .models import Equipment, EquipmentEvent, Run, Stage, StageLog


@admin.register(Stage)
class StageAdmin(admin.ModelAdmin):
    list_display = ("position", "name", "controller", "online", "last_alive", "edit_stage")
    list_display_links = ("name", "edit_stage")
    ordering = ("position",)
    config_fields = ("position", "name", "controller")
    readonly_fields = ("online", "last_alive", "auto_status", "status_at", "last_ack", "last_completion")

    def get_fieldsets(self, request, obj=None):
        configuration = {"fields": self.config_fields}
        if obj and Run.objects.filter(active=True).exists():
            configuration["description"] = "Controller assignments are locked during an active run."
        sections = [("Stage configuration", configuration)]
        if obj:
            sections.append(("Live MQTT readings", {"fields": self.readonly_fields}))
        return sections

    @admin.display(description="Action")
    def edit_stage(self, obj):
        return "Edit"

    def get_readonly_fields(self, request, obj=None):
        if obj and Run.objects.filter(active=True).exists():
            return self.readonly_fields + ("controller",)
        return self.readonly_fields

    def get_form(self, request, obj=None, **kwargs):
        kwargs["help_texts"] = {
            "controller": "Changing the controller clears this stage's equipment and live readings.",
        }
        return super().get_form(request, obj, **kwargs)

    def save_model(self, request, obj, form, change):
        if change and "controller" not in form.changed_data:
            # Avoid overwriting MQTT updates received while editing a stage.
            obj.save(update_fields=form.changed_data)
        else:
            super().save_model(request, obj, form, change)

    def has_delete_permission(self, request, obj=None):
        return False


class RunStateForm(forms.ModelForm):
    state = forms.ChoiceField()
    verified_stopped = forms.BooleanField(
        required=False,
        label="I verified locally that the plant has stopped",
        help_text="Saving STOPPED releases the start lock. It sends no command to the equipment.",
    )

    class Meta:
        model = Run
        fields = ("state",)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        run = self.instance
        choices = [(run.state, run.state)]
        if run.active and run.state in ("RUNNING", "INTERRUPTED"):
            choices.append(("STOPPED", "STOPPED"))
        else:
            self.fields["state"].disabled = True
            self.fields["verified_stopped"].disabled = True
            self.fields["verified_stopped"].widget = forms.HiddenInput()
        self.fields["state"].choices = choices

    def clean(self):
        data = super().clean()
        if "state" in self.changed_data and data.get("state") == "STOPPED" and not data.get("verified_stopped"):
            self.add_error("verified_stopped", "Confirm the plant has stopped before releasing the lock.")
        return data


@admin.register(Run)
class RunAdmin(admin.ModelAdmin):
    list_display = ("id", "started_at", "operator", "state", "active", "reason")
    form = RunStateForm
    list_display_links = ("id", "state")
    readonly_fields = [field.name for field in Run._meta.fields if field.name != "state"] + ["timing"]

    @admin.display(description="Process and equipment durations")
    def timing(self, obj):
        if obj.cycle_id is None:
            return None
        return render_to_string("treatment/run_timing.html", process_log(obj))

    def save_model(self, request, obj, form, change):
        if "state" in form.changed_data:
            obj.active = None
            obj.save(update_fields=["state", "active", "updated_at"])

    actions = ["confirm_stopped", "delete_selected"]

    @admin.action(permissions=["delete"], description="Delete selected inactive runs")
    def delete_selected(self, request, queryset):
        active = queryset.filter(active=True).first()
        if active:
            if active.state in ("RUNNING", "INTERRUPTED"):
                guidance = (
                    "Verify locally that the plant has stopped. Select this run and choose "
                    "the clear running or interrupted state action before deleting it."
                )
            else:
                guidance = "Wait for the pending command to resolve before deleting this run."
            self.message_user(
                request,
                f"Nothing deleted. Run {active.pk} is {active.state} and holds the start lock. {guidance}",
                messages.WARNING,
            )
            return
        return django_delete_selected(self, request, queryset)

    @admin.action(
        permissions=["change"],
        description="I verified the plant is stopped locally — clear running or interrupted state",
    )
    def confirm_stopped(self, request, queryset):
        runs = queryset.filter(state__in=("RUNNING", "INTERRUPTED"), active=True)
        count = runs.update(state="CLOSED", active=None, updated_at=timezone.now())
        if count:
            self.message_user(request, "Run closed. No equipment command was sent.")
        else:
            self.message_user(request, "No running or interrupted run selected.", messages.WARNING)

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return request.user.is_superuser and (obj is None or obj.active is None)

    def get_deleted_objects(self, objs, request):
        deleted, counts, perms, protected = super().get_deleted_objects(objs, request)
        # Django checks bulk delete permission without passing an individual object.
        if any(run.active for run in objs):
            protected.append("Active run. Verify the plant is stopped locally and clear the run first.")
        return deleted, counts, perms, protected

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser


@admin.register(Equipment)
class EquipmentAdmin(admin.ModelAdmin):
    list_display = ("equipment_code", "equipment_name", "stage", "stage__controller", "power", "last_started_at", "last_stopped_at", "updated_at")
    list_filter = ("stage",)
    search_fields = ("equipment_code", "equipment_name", "stage__name", "stage__controller")
    ordering = ("stage__position", "equipment_code")
    list_select_related = ("stage",)
    readonly_fields = ("power", "last_started_at", "last_stopped_at", "status", "updated_at")

    def get_fields(self, request, obj=None):
        if obj is None:
            return ("stage", "equipment_code", "equipment_name")
        return ("stage", "equipment_code", "equipment_name") + self.readonly_fields

    def get_readonly_fields(self, request, obj=None):
        if obj is not None:
            return self.readonly_fields + ("stage", "equipment_code")
        return self.readonly_fields

    def save_model(self, request, obj, form, change):
        if change:
            # Renaming equipment must not overwrite live MQTT readings.
            obj.save(update_fields=["equipment_name"])
        else:
            super().save_model(request, obj, form, change)

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(EquipmentEvent)
class EquipmentEventAdmin(admin.ModelAdmin):
    list_display = ("equipment_code", "equipment_name", "stage", "controller", "mode", "power", "observed_at", "on_seconds", "cycle_id")
    readonly_fields = ("on_seconds",)
    list_select_related = ("stage",)

    def get_queryset(self, request):
        previous = EquipmentEvent.objects.filter(
            stage_id=OuterRef("stage_id"), controller=OuterRef("controller"),
            equipment_code=OuterRef("equipment_code"), observed_at__lt=OuterRef("observed_at"),
        ).order_by("-observed_at", "-id")
        return super().get_queryset(request).annotate(
            prior_time=Subquery(previous.values("observed_at")[:1]),
            prior_power=Subquery(previous.values("power")[:1]),
            prior_cycle=Subquery(previous.values("cycle_id")[:1]),
        )

    @admin.display(description="Observed ON time (seconds)")
    def on_seconds(self, obj):
        if obj.power == "OFF" and obj.prior_power == "ON" and obj.prior_cycle == obj.cycle_id:
            return round((obj.observed_at - obj.prior_time).total_seconds(), 3)
        return None

    list_filter = ("stage", "mode", "power", "observed_at")
    search_fields = ("equipment_code", "equipment_name", "controller")
    date_hierarchy = "observed_at"

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(StageLog)
class StageLogAdmin(admin.ModelAdmin):
    list_display = ("stage", "controller", "event", "cycle_id", "observed_at", "device_seconds")
    readonly_fields = ("device_seconds",)

    @admin.display(description="Device duration (seconds)")
    def device_seconds(self, obj):
        ms = obj.details.get("total_running_ms")
        if obj.event == "COMPLETION" and obj.details.get("timing_valid") is True and type(ms) is int and ms >= 0:
            return ms / 1000
        return None

    list_filter = ("stage", "event", "observed_at")
    search_fields = ("controller", "stage__name")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
