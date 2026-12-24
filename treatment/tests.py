import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from mqtt.handlers import on_message
from .models import EquipmentEvent, Run, Stage
from mqtt.publisher import tick


@override_settings(MQTT_TIMEOUT=30)
class TreatmentTests(APITestCase):
    final_cycle = {
        "controller_id": "controller001", "mode": "AUTO", "auto_state": "IDLE",
        "asset_id": "controller001_pump1", "remaining_ms": 0,
        "reason": "CYCLE_COMPLETED", "event": "AUTO_CYCLE_COMPLETED",
    }

    def setUp(self):
        self.operator = get_user_model().objects.create_superuser(username="operator")
        self.client.force_authenticate(self.operator)
        self.broker = Mock()
        self.broker.publish.return_value.rc = 0
        # Simulate the separate worker while the API waits for publication.
        self.wait = self.enterContext(patch("treatment.views.sleep"))
        self.wait.side_effect = lambda seconds: tick(self.broker)
        for stage in Stage.objects.all():
            controller = stage.controller or f"Controller{stage.position + 2:03}"
            stage.controller = controller
            stage.save()
            self.send(controller, "heartbeat", "ALIVE")
            self.send(controller, "status", {"event": "AUTO_STATUS", "mode": "AUTO", "auto_state": "IDLE"})

    def send(self, controller, topic, data, retained=False):
        if isinstance(data, dict):
            data = json.dumps({"controller_id": controller.lower(), **data})
        message = SimpleNamespace(topic=f"aquapod/test/{controller}/{topic}",
                                  payload=data.encode(), retain=retained)
        on_message(None, None, message)

    def start(self):
        stage = Stage.objects.get(controller="Controller001")
        return self.client.post("/treatment/start/", {"stage_id": stage.pk}, format="json")

    def test_one_command_and_controller_completion(self):
        Stage.objects.exclude(controller="Controller001").update(last_alive=None, controller=None)
        Stage.objects.filter(controller="Controller001").update(status_at=None, auto_status={})
        self.assertTrue(self.client.get("/treatment/status/").data["can_start"])
        response = self.start()
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.data["state"], "WAITING_ACK")
        run = Run.objects.get(pk=response.data["run_id"])
        self.assertEqual(run.operator, self.operator)
        self.assertEqual(run.starter.controller, "Controller001")
        self.assertEqual(response.data["stage_id"], run.starter_id)
        self.assertEqual(response.data["controller"], "Controller001")
        self.broker.publish.assert_called_once()
        self.assertEqual(self.start().status_code, 409)
        tick(self.broker)
        tick(self.broker)
        self.broker.publish.assert_called_once_with(
            "aquapod/test/Controller001/asset/set", '{"command":"ON"}', qos=0, retain=False
        )
        self.send("Controller001", "ack", {"command": "ON", "accepted": True, "cycle_id": 2})
        self.send("Controller001", "completion", {"cycle_id": 1, "result": "OK"})
        self.send("Controller001", "completion", {"cycle_id": 2, "result": "FAILED"})
        self.assertEqual(Run.objects.get().progress, {})
        tick(self.broker)
        self.assertEqual(Run.objects.get().state, "RUNNING")
        self.assertEqual(self.start().status_code, 409)
        self.send("Controller001", "completion", {"cycle_id": 2, "result": "OK"})
        self.assertEqual(Run.objects.get().state, "RUNNING")
        self.broker.publish.assert_called_once()

    def test_controller001_offline_blocks_automatic_start(self):
        self.send("Controller001", "heartbeat", "OFFLINE")
        status = self.client.get("/treatment/status/").data
        self.assertFalse(status["can_start"])
        self.assertIn("Controller001: offline", status["blockers"])
        response = self.start()
        self.assertEqual(response.status_code, 409)
        self.assertIn("Controller001: offline", response.data["blockers"])
        self.assertFalse(Run.objects.exists())
        self.broker.publish.assert_not_called()

    def test_offline_and_retained_heartbeat(self):
        Stage.objects.filter(controller="Controller001").update(last_alive=timezone.now() - timedelta(seconds=31))
        self.send("Controller001", "heartbeat", "ALIVE", retained=True)
        self.assertEqual(self.start().status_code, 409)
        self.send("Controller001", "heartbeat", "ALIVE")
        def disconnect_before_publish(seconds):
            self.send("Controller001", "heartbeat", "OFFLINE")
            tick(self.broker)

        self.wait.side_effect = disconnect_before_publish
        self.assertEqual(self.start().status_code, 503)
        self.broker.publish.assert_not_called()

    def test_assets_and_faults(self):
        for asset, fields in [("pump1", {"pump": "OFF", "fault_active": True}),
                              ("level1", {"level": "NOT_REACHED"})]:
            self.send("Controller001", "status", {"event": "ASSET_STATUS", "asset_id": asset, **fields})
        status = self.client.get("/treatment/status/").data
        self.assertEqual(len(status["stages"][0]["equipment"]), 2)
        self.assertFalse(status["can_start"])

    def test_operator_permission(self):
        self.client.force_authenticate(get_user_model().objects.create_user(username="viewer"))
        self.assertEqual(self.start().status_code, 403)

    def test_rejected_ack(self):
        self.start()
        tick(self.broker)
        self.send("Controller001", "ack", {"cycle_id": 2, "command": "ON", "accepted": False})
        self.assertEqual(Run.objects.get().state, "REJECTED")

    def test_no_ack_prevents_another_start(self):
        self.start()
        tick(self.broker)
        Run.objects.update(updated_at=timezone.now() - timedelta(seconds=11))
        tick(self.broker)
        self.assertEqual(Run.objects.get().state, "INTERRUPTED")
        self.assertEqual(self.start().status_code, 409)
        self.broker.publish.assert_called_once()

    def test_retained_or_mismatched_status_cannot_replace_equipment(self):
        data = {"event": "ASSET_STATUS", "asset_id": "controller001_pump1", "pump": "ON"}
        self.send("Controller001", "status", data)
        data["pump"] = "OFF"
        self.send("Controller001", "status", data, retained=True)
        data["controller_id"] = "controller002"
        self.send("Controller001", "status", data)
        stage = Stage.objects.get(controller="Controller001")
        self.assertEqual(stage.equipment.get().status["pump"], "ON")
        self.assertFalse(self.client.get("/treatment/status/").data["can_start"])

    def test_equipment_changes_by_code(self):
        data = {"event": "ASSET_STATUS", "asset_id": "controller001_pump1", "cycle_id": 2}
        for power in ["OFF", "ON", "ON", "OFF", "OFF"]:
            self.send("Controller001", "status", {**data, "pump": power})
        self.send("Controller001", "status", {
            "event": "ASSET_STATUS", "asset_id": "level1", "enabled": True, "level": "NOT_REACHED",
        })
        events = list(EquipmentEvent.objects.order_by("id"))
        self.assertEqual([event.power for event in events], ["ON", "OFF"])
        self.assertEqual([event.mode for event in events], ["AUTO", "AUTO"])
        self.assertEqual(events[0].equipment_code, data["asset_id"])
        self.assertEqual(events[1].cycle_id, 2)
        stage = Stage.objects.get(controller="Controller001")
        pump = stage.equipment.get(equipment_code=data["asset_id"])
        self.assertEqual(pump.last_started_at, events[0].observed_at)
        self.assertEqual(pump.last_stopped_at, events[1].observed_at)
        self.assertEqual(pump.power, "OFF")
        self.assertEqual(stage.equipment.get(equipment_code="level1").power, "")

    def test_equipment_code_mapping(self):
        data = {"event": "ASSET_STATUS", "equipment_code": "P001", "pump": "ON"}
        self.send("Controller001", "status", data)
        self.send("Controller001", "status", {
            "event": "ASSET_STATUS", "asset_id": "P001", "pump": "OFF",
        })
        equipment = self.client.get("/treatment/status/").data["stages"][0]["equipment"]
        self.assertEqual(len(equipment), 1)
        self.assertEqual(equipment[0]["equipment_code"], "P001")
        self.assertEqual(EquipmentEvent.objects.filter(equipment_code="P001").count(), 2)

    def test_admin_add_equipment(self):
        self.client.force_login(self.operator)
        stage = Stage.objects.get(controller="Controller001")
        url = "/admin/treatment/equipment/add/"
        self.assertContains(self.client.get("/admin/treatment/equipment/"), url)
        self.assertNotContains(self.client.get(url), 'name="power"')
        response = self.client.post(url, {"stage": stage.pk, "equipment_code": "P001", "equipment_name": "Feed Pump"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(stage.equipment.get().status, {})
        self.send("Controller001", "status", {
            "event": "ASSET_STATUS", "equipment_code": "P001", "pump": "ON",
        })
        self.assertEqual(stage.equipment.get().power, "ON")
        pump = stage.equipment.get()
        self.assertEqual(pump.equipment_name, "Feed Pump")
        response = self.client.post(
            f"/admin/treatment/equipment/{pump.pk}/change/",
            {"equipment_name": "Waste Water Pump"},
        )
        self.assertEqual(response.status_code, 302)
        pump.refresh_from_db()
        self.assertEqual(pump.equipment_name, "Waste Water Pump")
        self.assertEqual(EquipmentEvent.objects.get().equipment_name, "Feed Pump")
        events = self.client.get("/admin/treatment/equipmentevent/", {"q": "Feed Pump"})
        self.assertContains(events, "Feed Pump", html=False)
        self.assertContains(events, "P001")
        self.assertEqual(pump.power, "ON")

    def test_event_preserves_reported_mode(self):
        data = {"event": "ASSET_STATUS", "equipment_code": "P001"}
        self.send("Controller001", "status", {**data, "pump": "ON", "mode": "AUTO"})
        self.send("Controller001", "status", {**data, "pump": "OFF", "mode": "MANUAL"})
        modes = EquipmentEvent.objects.order_by("id").values_list("mode", flat=True)
        self.assertEqual(list(modes), ["AUTO", "MANUAL"])

    def test_stage_list_and_removed_equipment_route(self):
        response = self.client.get("/treatment/stages/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["stage_count"], 7)
        self.assertEqual(response.data["equipment_count"], 0)
        first = response.data["stages"][0]
        self.assertEqual(first["position"], 1)
        url = f"/treatment/stages/{first['id']}/equipment/"
        self.assertEqual(self.client.get(url).status_code, 404)

        self.assertEqual(self.client.get("/treatment/stages/equipment/").status_code, 404)

    def test_stage_logs(self):
        stage = Stage.objects.get(controller="Controller001")
        url = f"/treatment/stages/{stage.pk}/logs/"
        for remaining in (1000, 500):
            self.send(stage.controller, "status", {
                "event": "AUTO_STATUS", "cycle_id": 3, "auto_state": "PUMP001",
                "remaining_ms": remaining,
            })
        self.send(stage.controller, "ack", {"cycle_id": 3, "accepted": True})
        self.send(stage.controller, "completion", {"cycle_id": 3, "result": "OK"})
        self.send("Controller002", "completion", {"cycle_id": 3, "result": "OK"})
        logs = self.client.get(url, {"cycle_id": 3}).data["results"]
        self.assertEqual([row["event"] for row in logs], ["COMPLETION", "ACK", "AUTO_STATUS"])
        self.assertEqual(self.client.get("/treatment/stages/logs/?cycle_id=3").data["count"], 4)
        self.assertEqual(self.client.get(url, {"cycle_id": "bad"}).status_code, 400)
        self.assertEqual(self.client.get("/treatment/stages/0/logs/").status_code, 404)
        self.send(stage.controller, "status", {
            "event": "ASSET_STATUS", "equipment_code": "P001", "pump": "ON",
        })
        equipment_url = f"/treatment/stages/{stage.pk}/equipment/logs/"
        self.assertEqual(self.client.get(equipment_url).data["results"][0]["power"], "ON")
        self.client.force_authenticate(user=None)
        self.assertEqual(self.client.get(url).status_code, 401)

    def test_controller_heartbeat_field_updates_online_status(self):
        stage = Stage.objects.get(controller="Controller001")
        self.send(stage.controller, "heartbeat", "OFFLINE")
        stage.refresh_from_db()
        self.assertFalse(stage.online)

        self.send(stage.controller, "heartbeat", {
            "controller_id": "controller001", "event": "HEARTBEAT",
            "Heartbeat": "ALIVE", "controller_state": "IDLE", "timestamp": 0,
        })
        stage.refresh_from_db()
        self.assertIsNotNone(stage.last_alive)
        self.assertTrue(stage.online)
        self.assertTrue(self.client.get("/treatment/stages/").data["stages"][0]["online"])

        self.send(stage.controller, "heartbeat", {"Heartbeat": "OFFLINE"})
        stage.refresh_from_db()
        self.assertFalse(stage.online)

    def test_missing_worker_cancels_start(self):
        self.wait.side_effect = None
        response = self.start()
        self.assertEqual(response.status_code, 503)
        tick(self.broker)
        self.broker.publish.assert_not_called()

    def test_publish_failure_is_reported_without_retry(self):
        self.broker.publish.return_value.rc = 4
        response = self.start()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.data["state"], "INTERRUPTED")
        tick(self.broker)
        self.broker.publish.assert_called_once()


    def test_downstream_completion_cannot_release_run(self):
        self.start()
        self.send("Controller001", "ack", {"command": "ON", "accepted": True, "cycle_id": 5})
        self.send("Controller002", "completion", {"cycle_id": 5, "result": "OK"})
        self.assertTrue(Run.objects.get().active)
        self.assertEqual(self.start().status_code, 409)

    def test_non_idle_controller_blocks_start(self):
        Stage.objects.filter(controller="Controller001").update(auto_status={"auto_state": "RUNNING"})
        response = self.start()
        self.assertEqual(response.status_code, 409)
        message = "The process is currently running in AUTO mode."
        self.assertEqual(response.data["blockers"], [message])
        self.assertIn(message, self.client.get("/treatment/status/").data["blockers"])
        self.broker.publish.assert_not_called()

    def test_unknown_completion_does_not_unlock(self):
        self.assertEqual(self.start().status_code, 202)
        self.send("Controller001", "ack", {"command": "ON", "accepted": True, "cycle_id": 5})
        self.send("Controller001", "completion", {"cycle_id": 5, "result": "OK"})
        self.assertTrue(Run.objects.get().active)

    def test_automatic_start_validates_stage(self):
        url = "/treatment/start/"
        other = Stage.objects.exclude(controller="Controller001").first()
        for body in ({}, {"stage_id": "bad"}, {"stage_id": other.pk}):
            self.assertEqual(self.client.post(url, body, format="json").status_code, 400)
        self.assertEqual(self.client.post(url, {"stage_id": 999999}).status_code, 404)
        self.assertFalse(Run.objects.exists())
        self.broker.publish.assert_not_called()

    def test_remapping_before_publish_blocks_command(self):
        def remap(seconds):
            Stage.objects.filter(controller="Controller001").update(controller=None)
            tick(self.broker)

        self.wait.side_effect = remap
        response = self.start()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.data["state"], "BLOCKED")
        self.broker.publish.assert_not_called()

    def test_admin_clear_then_delete_run(self):
        self.client.force_login(self.operator)
        run = Run.objects.create(operator=self.operator, starter=Stage.objects.first(), state="RUNNING")
        url = "/admin/treatment/run/"
        delete = {"action": "delete_selected", "_selected_action": run.pk, "post": "yes"}
        response = self.client.post(url, delete, follow=True)
        self.assertContains(response, "holds the start lock")
        self.assertContains(response, "Verify locally that the plant has stopped")
        run.refresh_from_db()
        self.assertTrue(run.active)
        self.assertEqual(self.client.post(f"{url}{run.pk}/delete/", {"post": "yes"}).status_code, 403)
        self.client.post(url, {"action": "confirm_stopped", "_selected_action": run.pk})
        run.refresh_from_db()
        self.assertEqual(run.state, "CLOSED")
        self.assertIsNone(run.active)
        self.client.post(url, delete)
        self.assertFalse(Run.objects.filter(pk=run.pk).exists())
        self.broker.publish.assert_not_called()

    def test_admin_cannot_clear_pending_command(self):
        self.client.force_login(self.operator)
        run = Run.objects.create(operator=self.operator, starter=Stage.objects.first(), state="PUBLISHING")
        self.client.post("/admin/treatment/run/", {"action": "confirm_stopped", "_selected_action": run.pk})
        run.refresh_from_db()
        self.assertTrue(run.active)
        self.assertEqual(run.state, "PUBLISHING")

    def test_controller_power_reports(self):
        controller = "Controller001"
        stage = Stage.objects.get(controller=controller)
        report = dict(event="POWER_STATUS", status="POWER_NORMAL", input_voltage=5.109,
                      controller_id="controller001", power_fault=False)
        self.send(controller, "power", report)
        self.send(controller, "power", dict(report, power_fault=True), retained=True)
        self.send(controller, "power", dict(report, power_fault="false"))
        self.send(controller, "power", dict(report, controller_id="controller003"))
        for url in ("/treatment/status/", "/treatment/stages/"):
            first, second = self.client.get(url).json()["stages"][:2]
            self.assertEqual(first["power_state"], "OFF")
            self.assertEqual(first["power_status"], report)
            self.assertIsNotNone(first["power_status_at"])
            self.assertEqual(second["power_state"], "UNKNOWN")
        self.send(controller, "power", dict(report, power_fault=True))
        self.assertEqual(self.client.get("/treatment/stages/").json()["stages"][0]["power_state"], "NORMAL")
        logs = self.client.get(f"/treatment/stages/{stage.pk}/logs/").json()["results"]
        self.assertEqual(sum(log["event"] == "POWER_STATUS" for log in logs), 2)
        stage.refresh_from_db()
        self.assertFalse(stage.equipment.exists())

    def test_all_stages_with_equipment(self):
        url = "/treatment/stages/"
        stages = list(Stage.objects.order_by("position"))
        for stage, code in [(stages[0], "P02"), (stages[0], "P01"), (stages[1], "P03")]:
            stage.equipment.create(equipment_code=code, equipment_name=f"Pump {code}")
        with self.assertNumQueries(2):
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual([s["id"] for s in response.data["stages"]], [s.pk for s in stages])
        self.assertEqual(response.data["stage_count"], len(stages))
        self.assertEqual(response.data["equipment_count"], 3)
        self.assertEqual(response.data["online_equipment_count"], 3)
        first, second, third = response.data["stages"][:3]
        self.assertEqual([s["equipment_count"] for s in (first, second, third)], [2, 1, 0])
        self.assertEqual([e["equipment_code"] for e in first["equipment"]], ["P01", "P02"])
        self.assertEqual(second["equipment"][0]["equipment_name"], "Pump P03")
        self.assertEqual(third["equipment"], [])
        self.client.force_authenticate(None)
        self.assertEqual(self.client.get(url).status_code, 401)

    def test_only_controller001_final_cycle_stops_matching_run(self):
        self.assertEqual(self.start().status_code, 202)
        self.send("Controller001", "ack", {"command": "ON", "accepted": True, "cycle_id": 2})
        self.send("Controller001", "completion", {"event": "AUTO_CYCLE_COMPLETED", "cycle_id": 2})
        final = {
            "event": "PROCESS_COMPLETED", "mode": "AUTO", "cycle_id": 2,
            "auto_state": "MOTOR_2_2V", "asset_id": "controller003_motor1",
            "motor": "OFF", "reason": "DURATION_COMPLETED", "timing_valid": True,
        }
        for changes in ({"cycle_id": 1}, {"motor": "ON"}, {"timing_valid": False}):
            self.send("Controller003", "completion", {**final, **changes})
        self.send("Controller003", "completion", final, retained=True)
        self.send("Controller002", "completion", final)
        self.assertTrue(Run.objects.get().active)
        self.send("Controller003", "completion", final)
        final = dict(self.final_cycle, cycle_id=2)
        for changes in ({"cycle_id": 1}, {"event": "LOCAL_CYCLE_COMPLETED"},
                        {"event": "WW_STAGE_COMPLETED"}, {"auto_state": "RUNNING"}):
            self.send("Controller001", "completion", {**final, **changes})
        self.send("Controller001", "completion", final, retained=True)
        self.send("Controller003", "completion", dict(final, controller_id="controller003"))
        self.assertTrue(Run.objects.get().active)
        self.send("Controller001", "completion", final)
        run = Run.objects.get()
        self.assertEqual(run.state, "STOPPED")
        self.assertIsNone(run.active)
        self.assertEqual(run.progress["Controller001"]["cycle_id"], 2)
        self.assertTrue(self.client.get("/treatment/status/").data["can_start"])
        self.broker.publish.assert_called_once()

    def test_intermediate_controller003_completions_keep_lock(self):
        self.assertEqual(self.start().status_code, 202)
        self.send("Controller001", "ack", {"command": "ON", "accepted": True, "cycle_id": 2})
        for state, asset, output in [
            ("HOLD_2", "controller003_pump2", "pump"),
            ("HOLD_3", "controller003_motor1", "motor"),
        ]:
            self.send("Controller003", "completion", {
                "event": "PROCESS_COMPLETED", "cycle_id": 2, "mode": "AUTO",
                "auto_state": state, "asset_id": asset, output: "OFF",
                "reason": "DURATION_COMPLETED", "timing_valid": True,
            })
            run = Run.objects.get()
            self.assertEqual(run.state, "RUNNING")
            self.assertTrue(run.active)

    def test_stage_and_equipment_current_state(self):
        url = "/treatment/stages/"
        self.send("Controller001", "status", {"event": "AUTO_STATUS", "auto_state": "PUMP001"})
        for code, fields in [
            ("level", {"level": "NOT_REACHED"}),
            ("pump", {"state": "RUNNING", "pump": "ON"}),
            ("valve", {"valve": "OFF"}),
        ]:
            self.send("Controller001", "status", {"event": "ASSET_STATUS", "asset_id": code, **fields})
        stage = self.client.get(url).data["stages"][0]
        self.assertEqual(stage["current_state"], "PUMP001")
        self.assertEqual([e["current_state"] for e in stage["equipment"]], ["NOT_REACHED", "RUNNING", "OFF"])
        stale = timezone.now() - timedelta(seconds=31)
        source = Stage.objects.get(pk=stage["id"])
        source.equipment.update(updated_at=stale)
        Stage.objects.filter(pk=source.pk).update(status_at=stale)
        stage = self.client.get(url).data["stages"][0]
        self.assertEqual(stage["current_state"], "UNKNOWN")
        self.assertEqual(stage["equipment"][1]["current_state"], "UNKNOWN")
        self.assertEqual(stage["equipment"][1]["power"], "ON")
        self.send("Controller001", "heartbeat", "OFFLINE")
        self.assertEqual(self.client.get(url).data["stages"][0]["current_state"], "OFFLINE")

    def test_process_history_untagged_downstream_activity(self):
        run = Run.objects.create(operator=self.operator, starter=Stage.objects.get(controller="Controller001"),
                                 cycle_id=9, state="INTERRUPTED")
        for controller, code, extra in [
            ("Controller004", "clarifier", {}),
            ("Controller005", "daf", {}),
            ("Controller005", "manual", {"mode": "MANUAL"}),
            ("Controller004", "other", {"cycle_id": 8}),
            ("Controller003", "upstream", {}),
        ]:
            self.send(controller, "status", dict(event="ASSET_STATUS", asset_id=code, power="ON", **extra))
        Run.objects.filter(pk=run.pk).update(started_at=timezone.now() - timedelta(seconds=30))
        run.refresh_from_db()
        for sequence in (1, 2):
            self.send("Controller004", "completion", dict(
                event="PROCESS_COMPLETED", asset_id="motor", timing_valid=True,
                total_running_ms=5000, sequence=sequence,
            ))
        self.send("Controller005", "completion", dict(event="PROCESS_COMPLETED", asset_id="manual", mode="MANUAL"))
        run.active = None
        run.state = "STOPPED"
        run.save()
        self.send("Controller005", "status", dict(event="ASSET_STATUS", asset_id="late", power="ON"))
        result = self.client.get("/treatment/logs/", {"run_id": run.pk}).json()
        codes = {item["equipment_code"] for stage in result["stages"] for item in stage["equipment"]}
        self.assertEqual(codes, {"clarifier", "daf", "motor"})
        motor = next(e for s in result["stages"] for e in s["equipment"] if e["equipment_code"] == "motor")
        self.assertEqual([i["duration_seconds"] for i in motor["intervals"]], [5])

    def test_process_history_durations_and_run_boundaries(self):
        from .models import StageLog

        stage = Stage.objects.get(controller="Controller003")
        run = Run.objects.create(operator=self.operator, starter=stage, cycle_id=9, state="STOPPED", active=None)
        base = timezone.now() - timedelta(seconds=100)
        Run.objects.filter(pk=run.pk).update(started_at=base)
        common = dict(stage=stage, controller=stage.controller, cycle_id=9)
        for second, power in [(-5, "OFF"), (2, "ON"), (12, "OFF"), (14, "ON"), (17, "OFF")]:
            EquipmentEvent.objects.create(**common, equipment_code="pump", power=power,
                                          observed_at=base + timedelta(seconds=second))
        StageLog.objects.create(**common, event="COMPLETION", observed_at=base + timedelta(seconds=40),
            details={"event": "PROCESS_COMPLETED", "asset_id": "controller003_motor1", "cycle_id": 9,
                     "controller_id": "controller003", "mode": "AUTO", "auto_state": "MOTOR_2_2V",
                     "motor": "OFF", "reason": "DURATION_COMPLETED", "timing_valid": True,
                     "total_running_ms": 5000})
        StageLog.objects.create(stage=Stage.objects.get(controller="Controller001"),
            controller="Controller001", event="COMPLETION", cycle_id=9,
            observed_at=base + timedelta(seconds=65), details=dict(self.final_cycle, cycle_id=9))
        later = Run.objects.create(operator=self.operator, starter=stage, cycle_id=9, state="RUNNING")
        EquipmentEvent.objects.create(**common, equipment_code="pump", power="ON")
        url = "/treatment/logs/"
        result = self.client.get(url, {"run_id": run.pk}).json()
        self.assertEqual(result["duration_seconds"], 65)
        mixing = next(s for s in result["stages"] if s["stage_id"] == stage.pk)
        self.assertEqual(set(mixing), {"stage_id", "stage_name", "equipment"})
        motor, pump = mixing["equipment"]
        for item in mixing["equipment"]:
            self.assertEqual(set(item), {"equipment_code", "equipment_name", "intervals"})
            for interval in item["intervals"]:
                self.assertEqual(set(interval), {"started_at", "ended_at", "duration_seconds"})
        self.assertEqual(motor["intervals"][0]["duration_seconds"], 5)
        self.assertEqual([i["duration_seconds"] for i in pump["intervals"]], [10, 3])
        for other in result["stages"]:
            if other["stage_id"] != stage.pk:
                self.assertEqual(other["equipment"], [])
        for params in ({}, {"cycle_id": 9}):
            current = self.client.get(url, params).json()
            self.assertEqual(current["run_id"], later.pk)
            self.assertIsNone(current["duration_seconds"])
            self.assertIn("elapsed_seconds", current)
            current_stage = next(s for s in current["stages"] if s["stage_id"] == stage.pk)
            interval = current_stage["equipment"][0]["intervals"][0]
            self.assertIsNone(interval["ended_at"])
            self.assertIsNone(interval["duration_seconds"])
        self.assertEqual(self.client.get(url, {"run_id": -1}).status_code, 400)
        self.assertEqual(self.client.get(url, {"cycle_id": 99}).status_code, 404)
        self.client.force_authenticate(None)
        self.assertEqual(self.client.get(url).status_code, 401)

    def test_admin_stage_edit(self):
        self.client.force_login(self.operator)
        stage = Stage.objects.get(controller="Controller001")
        url = f"/admin/treatment/stage/{stage.pk}/change/"
        self.assertContains(self.client.get("/admin/treatment/stage/"), f'href="{url}">Edit</a>')
        self.assertContains(self.client.get(url), 'name="controller"')
        Run.objects.create(operator=self.operator, starter=stage, state="RUNNING")
        self.assertNotContains(self.client.get(url), 'name="controller"')
        response = self.client.post(url, {"name": "Inlet", "position": 99, "controller": "Other"})
        self.assertEqual(response.status_code, 302)
        stage.refresh_from_db()
        self.assertEqual((stage.name, stage.position, stage.controller), ("Inlet", 99, "Controller001"))
        self.assertTrue(stage.online)

    def test_admin_add_and_edit_stage_configuration(self):
        self.client.force_login(self.operator)
        url = "/admin/treatment/stage/"
        self.assertContains(self.client.get(url), url + "add/")
        data = {"name": "Outlet", "position": 8, "controller": "Controller008"}
        self.assertEqual(self.client.post(url + "add/", data).status_code, 302)
        stage = Stage.objects.get(name="Outlet")
        edit = f"{url}{stage.pk}/change/"
        self.assertContains(self.client.get(edit), "Live MQTT readings")
        data.update(name="Outlet Tank", position=9, controller="Controller009")
        self.assertEqual(self.client.post(edit, data).status_code, 302)
        stage.refresh_from_db()
        self.assertEqual((stage.name, stage.position, stage.controller), ("Outlet Tank", 9, "Controller009"))
        self.assertFalse(stage.online)

    def test_online_equipment_counts(self):
        for controller in ("Controller001", "Controller002"):
            for code in ("pump", "valve"):
                self.send(controller, "status", {"event": "ASSET_STATUS", "asset_id": code, code: "OFF"})
        self.send("Controller002", "heartbeat", "OFFLINE")
        stage = Stage.objects.get(controller="Controller001")
        stage.equipment.filter(equipment_code="pump").update(updated_at=timezone.now() - timedelta(seconds=31))
        with self.assertNumQueries(2):
            data = self.client.get("/treatment/stages/").data
        self.assertEqual(data["equipment_count"], 4)
        self.assertEqual(data["online_equipment_count"], 2)
        self.assertEqual(data["stages"][0]["online_equipment_count"], 2)
        self.assertEqual(data["stages"][1]["online_equipment_count"], 0)
        self.assertEqual([e["online"] for e in data["stages"][0]["equipment"]], [True, True])
        self.assertFalse(any(e["online"] for e in data["stages"][1]["equipment"]))

    def test_admin_edit_run_state(self):
        self.client.force_login(self.operator)
        for state in ("RUNNING", "INTERRUPTED"):
            run = Run.objects.create(operator=self.operator, starter=Stage.objects.first(), state=state)
            url = f"/admin/treatment/run/{run.pk}/change/"
            self.assertContains(self.client.get(url), 'value="STOPPED"')
            self.assertContains(self.client.post(url, {"state": "STOPPED"}), "Confirm the plant")
            run.refresh_from_db()
            self.assertTrue(run.active)
            response = self.client.post(url, {"state": "STOPPED", "verified_stopped": "on"})
            self.assertEqual(response.status_code, 302)
            run.refresh_from_db()
            self.assertEqual(run.state, "STOPPED")
            self.assertIsNone(run.active)
        self.broker.publish.assert_not_called()

    def test_admin_cannot_edit_publishing_state(self):
        self.client.force_login(self.operator)
        run = Run.objects.create(operator=self.operator, starter=Stage.objects.first(), state="PUBLISHING")
        url = f"/admin/treatment/run/{run.pk}/change/"
        self.assertNotContains(self.client.get(url), 'value="STOPPED"')
        self.client.post(url, {"state": "STOPPED", "verified_stopped": "on"})
        run.refresh_from_db()
        self.assertEqual(run.state, "PUBLISHING")
        self.assertTrue(run.active)

    def test_auto_running_and_completed_but_locked_messages(self):
        self.start()
        self.send("Controller001", "ack", {"command": "ON", "accepted": True, "cycle_id": 4})
        self.assertEqual(self.start().data["blockers"], ["The process is currently running in AUTO mode."])
        self.send("Controller001", "status", {"event": "AUTO_STATUS", "mode": "AUTO",
                  "auto_state": "IDLE", "cycle_id": 4, "reason": "CYCLE_COMPLETED"})
        self.assertIn("still open", self.start().data["blockers"][0])
        self.broker.publish.assert_called_once()

    def test_worker_recovers_logged_completion_only_after_matching_ack(self):
        from mqtt.client import reset_connection
        from .models import StageLog

        self.start()
        self.send("Controller001", "ack", {"command": "ON", "accepted": True, "cycle_id": 4})
        run = Run.objects.get()
        self.send("Controller001", "status", {"event": "AUTO_STATUS", "mode": "AUTO",
                  "auto_state": "IDLE", "cycle_id": 4, "reason": "CYCLE_COMPLETED"})
        data = dict(self.final_cycle, cycle_id=4)
        Stage.objects.filter(pk=run.starter_id).update(last_completion=data)
        log = StageLog.objects.create(
            stage=run.starter, controller="Controller001", details=data,
            event="COMPLETION", cycle_id=4, observed_at=run.started_at - timedelta(seconds=1),
        )
        tick(self.broker)
        self.assertTrue(Run.objects.get().active)
        log.observed_at = timezone.now()
        log.save()
        tick(self.broker)
        reset_connection()
        run.refresh_from_db()
        self.assertEqual(run.state, "STOPPED")
        self.assertIsNone(run.active)
        self.broker.publish.assert_called_once()

    def test_admin_durations_in_seconds(self):
        from .models import StageLog

        self.client.force_login(self.operator)
        stage = Stage.objects.get(controller="Controller003")
        run = Run.objects.create(operator=self.operator, starter=stage, cycle_id=3, state="STOPPED", active=None)
        base = timezone.now() - timedelta(minutes=5)
        Run.objects.filter(pk=run.pk).update(started_at=base)
        common = dict(stage=stage, controller=stage.controller, cycle_id=3)
        for power, ms in [("ON", 1000), ("OFF", 121083)]:
            EquipmentEvent.objects.create(**common, equipment_code="pump", power=power,
                                          observed_at=base + timedelta(milliseconds=ms))
        StageLog.objects.create(**common, event="COMPLETION", observed_at=base + timedelta(seconds=122),
            details={"event": "PROCESS_COMPLETED", "asset_id": "pump", "timing_valid": True,
                     "total_running_ms": 120012})
        self.assertContains(self.client.get("/admin/treatment/equipmentevent/"), "120.083")
        self.assertContains(self.client.get("/admin/treatment/stagelog/"), "120.012")
        self.assertContains(self.client.get(f"/admin/treatment/run/{run.pk}/change/"), "120.012")

    def test_completion_only_motor_is_registered_without_overwriting_live_status(self):
        stage = Stage.objects.get(controller="Controller003")
        code = "controller003_motor1"
        completion = {"asset_id": code, "event": "PROCESS_COMPLETED", "motor": "OFF", "cycle_id": 8}
        self.send(stage.controller, "completion", completion, retained=True)
        self.assertFalse(stage.equipment.exists())
        self.send(stage.controller, "completion", completion)
        motor = stage.equipment.get(equipment_code=code)
        self.assertEqual(motor.status, {})
        stages = self.client.get("/treatment/stages/").data["stages"]
        mixing = next(s for s in stages if s["id"] == stage.pk)
        self.assertEqual(mixing["equipment"][0]["equipment_code"], code)
        self.assertEqual(mixing["equipment"][0]["current_state"], "UNKNOWN")
        motor.equipment_name = "Mixing Motor"
        motor.save()
        self.send(stage.controller, "status", {"asset_id": code, "event": "ASSET_STATUS", "motor": "ON"})
        self.send(stage.controller, "completion", completion)
        motor = stage.equipment.get()
        self.assertEqual(motor.power, "ON")
        self.assertEqual(motor.equipment_name, "Mixing Motor")

    def test_mixing_motor_status_records_power_transitions(self):
        stage = Stage.objects.get(controller="Controller003")
        code = "controller003_motor1"
        motor = stage.equipment.create(equipment_code=code, equipment_name="Mixing Motor")
        for power in ("OFF", "OFF", "ON", "ON", "OFF", "OFF"):
            self.send(stage.controller, "status", {
                "event": "MOTOR_STATUS", "asset_id": code, "cycle_id": 1,
                "mode": "AUTO", "motor": power,
                "state": "RUNNING" if power == "ON" else "IDLE",
            })
        motor.refresh_from_db()
        self.assertEqual(motor.status["event"], "MOTOR_STATUS")
        self.assertEqual(motor.power, "OFF")
        self.assertIsNotNone(motor.last_started_at)
        self.assertIsNotNone(motor.last_stopped_at)
        events = EquipmentEvent.objects.filter(stage=stage, equipment_code=code).order_by("id")
        self.assertEqual(list(events.values_list("power", "equipment_name", "cycle_id")),
                         [("ON", "Mixing Motor", 1), ("OFF", "Mixing Motor", 1)])

    def test_auto_cycle_fault_keeps_lock(self):
        self.start()
        self.send("Controller001", "ack", {"command": "ON", "accepted": True, "cycle_id": 1})
        self.send("Controller001", "completion", {
            "cycle_id": 1, "event": "AUTO_CYCLE_FAULT", "reason": "START_ACK_TIMEOUT",
        })
        self.send("Controller001", "completion", dict(self.final_cycle, cycle_id=1))
        run = Run.objects.get()
        self.assertEqual(run.state, "INTERRUPTED")
        self.assertTrue(run.active)
        self.assertIn("START_ACK_TIMEOUT", run.reason)

    def test_power_loss_recovery(self):
        from .process import finish

        url = "/treatment/recover/"
        stage = Stage.objects.get(controller="Controller001")
        for state in ("RUNNING", "INTERRUPTED"):
            run = Run.objects.create(operator=self.operator, starter=stage, state=state, cycle_id=8)
            headers = {"HTTP_X_CONFIRMED_STOPPED": "true"}
            self.assertEqual(self.client.post(url, **headers).status_code, 409)
            self.send(stage.controller, "status", {"event": "AUTO_STATUS", "mode": "AUTO", "auto_state": "IDLE"})
            self.assertEqual(self.client.post(url).status_code, 400)
            response = self.client.post(url, **headers)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data["run_id"], run.pk)
            finish(run, "INTERRUPTED", "Late worker update")
            run.refresh_from_db()
            self.assertEqual(run.state, "STOPPED")
            self.assertIsNone(run.active)
            self.assertEqual(run.progress["recovery"]["user_id"], self.operator.pk)
            self.assertEqual(self.client.post(url, **headers).status_code, 409)
        self.broker.publish.assert_not_called()

    def test_recovery_rejects_pending_unsafe_and_unauthorized_requests(self):
        url = "/treatment/recover/"
        stage = Stage.objects.get(controller="Controller001")
        run = Run.objects.create(operator=self.operator, starter=stage, state="PUBLISHING")
        headers = {"HTTP_X_CONFIRMED_STOPPED": "true"}
        self.assertEqual(self.client.post(url, **headers).status_code, 409)
        Run.objects.filter(pk=run.pk).update(state="RUNNING")
        self.send(stage.controller, "status", {"event": "AUTO_STATUS", "mode": "AUTO", "auto_state": "PUMP001"})
        self.assertEqual(self.client.post(url, **headers).status_code, 409)
        self.send(stage.controller, "status", {"event": "AUTO_STATUS", "mode": "AUTO", "auto_state": "IDLE"})
        self.send("Controller003", "status", {"event": "MOTOR_STATUS", "asset_id": "motor", "motor": "ON"})
        self.assertEqual(self.client.post(url, **headers).status_code, 409)
        self.send(stage.controller, "heartbeat", "OFFLINE")
        self.assertEqual(self.client.post(url, **headers).status_code, 409)
        self.client.force_authenticate(get_user_model().objects.create_user(username="viewer"))
        self.assertEqual(self.client.post(url, **headers).status_code, 403)
        self.client.force_authenticate(None)
        self.assertEqual(self.client.post(url, **headers).status_code, 401)
        run.refresh_from_db()
        self.assertTrue(run.active)
        self.broker.publish.assert_not_called()

    def test_recovery_never_falls_back_to_older_run(self):
        url = "/treatment/recover/"
        headers = {"HTTP_X_CONFIRMED_STOPPED": "true"}
        self.assertEqual(self.client.post(url, **headers).status_code, 404)
        stage = Stage.objects.get(controller="Controller001")
        old = Run.objects.create(operator=self.operator, starter=stage, state="INTERRUPTED")
        Run.objects.create(operator=self.operator, starter=stage, state="STOPPED", active=None)
        self.send(stage.controller, "status", {"event": "AUTO_STATUS", "mode": "AUTO", "auto_state": "IDLE"})
        self.assertEqual(self.client.post(url, **headers).status_code, 409)
        old.refresh_from_db()
        self.assertTrue(old.active)

    def test_fault_is_not_reported_as_running(self):
        self.send("Controller001", "status", {"event": "AUTO_STATUS", "mode": "AUTO",
                  "auto_state": "FAULT", "reason": "START_ACK_TIMEOUT"})
        response = self.start()
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data["blockers"], ["Controller001: last reported fault (START_ACK_TIMEOUT)"])
        Stage.objects.filter(controller="Controller001").update(status_at=None)
        self.assertIn("Waiting for a fresh Controller001 AUTO_STATUS.", self.start().data["blockers"])
        self.assertFalse(Run.objects.exists())
        self.broker.publish.assert_not_called()

    def test_handoff_timeout_reports_missing_daf_and_waits_for_auto_status(self):
        fault = {"mode": "AUTO", "reason": "START_ACK_TIMEOUT", "cycle_id": 1}
        self.send("Controller001", "ack", {**fault, "event": "HANDOFF_REJECTED", "accepted": False})
        self.send("Controller001", "status", {**fault, "event": "AUTO_STATUS", "auto_state": "FAULT"})
        self.send("Controller005", "heartbeat", "OFFLINE")
        self.send("Controller001", "heartbeat", {
            "Heartbeat": "ALIVE", "system_ready": True, "controller_state": "IDLE", "fault_active": False,
        })
        response = self.start()
        self.assertEqual(response.status_code, 409)
        self.assertIn("Controller005", str(response.data["blockers"]))
        self.send("Controller005", "heartbeat", "ALIVE")
        self.assertEqual(self.start().status_code, 409)
        self.send("Controller001", "status", {
            "mode": "AUTO", "event": "AUTO_STATUS", "auto_state": "IDLE", "fault_active": False,
        })
        self.assertTrue(self.client.get("/treatment/status/").data["can_start"])
        self.broker.publish.assert_not_called()
