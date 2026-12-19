from django.urls import path

from .views import EquipmentLogView, ProcessLogView, RecoverRunView, StageLogView, StageListView, StartTreatmentView, TreatmentStatusView

urlpatterns = [
    path("logs/", ProcessLogView.as_view(), name="process-logs"),
    path("stages/logs/", StageLogView.as_view(), name="stage-logs"),
    path("stages/<int:stage_id>/logs/", StageLogView.as_view(), name="stage-log"),
    path("stages/<int:stage_id>/equipment/logs/", EquipmentLogView.as_view(), name="equipment-log"),
    path("stages/", StageListView.as_view(), name="stage-list"),
    path("status/", TreatmentStatusView.as_view()),
    path("recover/", RecoverRunView.as_view(), name="recover-run"),
    path("start/", StartTreatmentView.as_view()),
]
