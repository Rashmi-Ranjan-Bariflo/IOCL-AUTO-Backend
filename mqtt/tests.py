from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import SimpleTestCase, TestCase
from paho.mqtt.client import topic_matches_sub

from treatment.models import StageLog
from .client import on_connect, show_message
from .handlers import on_message


class SubscriptionTests(TestCase):
    def test_controller_subscriptions(self):
        client = Mock()
        client.subscribe.side_effect = lambda topic, qos: (
            0,
            client.subscribe.call_count,
        )
        userdata = {"pending": {}, "write": Mock()}
        on_connect(client, userdata, None, SimpleNamespace(is_failure=False), None)
        filters = userdata["pending"].values()
        for controller in ("Controller001", "Controller002", "Controller003", "Controller004", "Controller005"):
            for suffix in (
                "asset/set",
                "ack",
                "status",
                "completion",
                "heartbeat",
                "alert",
                "power",
            ):
                topic = f"aquapod/test/{controller}/{suffix}"
                matches = sum(topic_matches_sub(f, topic) for f in filters)
                expected = suffix in ("ack", "status", "completion", "heartbeat") or (
                    suffix == "asset/set" and controller == "Controller001"
                )
                if suffix == "power":
                    expected = controller != "Controller002"
                self.assertEqual(matches, int(expected), topic)

    def test_asset_set_is_observed_only_for_controller001(self):
        for controller in ("Controller001", "Controller004", "Controller005"):
            for suffix, retained in (
                ("asset/set", False),
                ("asset/set", True),
                ("alert", False),
            ):
                message = SimpleNamespace(
                    topic=f"aquapod/test/{controller}/{suffix}",
                    payload=b'{"command":"ON"}',
                    retain=retained,
                )
                on_message(None, None, message)
        self.assertCountEqual(
            StageLog.objects.values_list("controller", "event"),
            [("Controller001", "ASSET_SET")],
        )


class MessageOutputTests(SimpleTestCase):
    @patch("mqtt.client.on_message")
    def test_topic_and_payload(self, handler):
        for suffix, payload, retained, expected in [
            ("status", b'{"motor":"OFF"}', False, '{"motor":"OFF"}'),
            ("heartbeat", b"ALIVE", False, "ALIVE"),
            ("status", b"old", True, "old"),
            ("status", bytes([255, 27]), False, r"\xff\x1b"),
        ]:
            topic = f"aquapod/test/Controller002/{suffix}"
            msg = SimpleNamespace(topic=topic, payload=payload, retain=retained)
            userdata = {"write": Mock()}
            show_message(None, userdata, msg)
            label = "Ignored retained message" if retained else "Received"
            userdata["write"].assert_called_once_with(
                f"\n{label}: {topic}\nPayload: {expected}"
            )
            handler.assert_called_with(None, userdata, msg)

    @patch("mqtt.client.on_message")
    def test_ack_highlight(self, handler):
        msg = SimpleNamespace(
            topic="aquapod/test/Controller001/ack",
            payload=b'{"accepted":true}',
            retain=False,
        )
        userdata = {
            "write": Mock(),
            "highlight_ack": Mock(side_effect=lambda text: "COLOR " + text),
        }
        show_message(None, userdata, msg)
        output = userdata["write"].call_args.args[0]
        self.assertIn("COLOR ========== MQTT ACK", output)
        self.assertIn(msg.topic, output)
        self.assertIn('Payload: {"accepted":true}', output)
        handler.assert_called_once_with(None, userdata, msg)

    @patch("mqtt.client.on_message")
    def test_highlight_only_selected_heartbeats(self, handler):
        for controller, suffix, highlighted in [
            ("Controller004", "heartbeat", True),
            ("Controller005", "heartbeat", True),
            ("Controller001", "heartbeat", True),
            ("Controller003", "heartbeat", True),
            ("Controller002", "heartbeat", False),
            ("Controller004", "status", False),
        ]:
            msg = SimpleNamespace(
                topic=f"aquapod/test/{controller}/{suffix}",
                payload=b"ALIVE",
                retain=False,
            )
            userdata = {
                "write": Mock(),
                "highlight_heartbeat": lambda text: "CYAN " + text,
            }
            show_message(None, userdata, msg)
            output = userdata["write"].call_args.args[0]
            self.assertEqual("CYAN ======= MQTT HEARTBEAT" in output, highlighted)
            self.assertIn(msg.topic, output)
            self.assertIn("Payload: ALIVE", output)
            handler.assert_called_with(None, userdata, msg)

    @patch("mqtt.client.on_message")
    def test_power_highlight(self, handler):
        for controller in ("Controller001", "Controller003", "Controller004", "Controller005"):
            msg = SimpleNamespace(
                topic=f"aquapod/test/{controller}/power",
                payload=b'{"power_fault":true}',
                retain=False,
            )
            userdata = {"write": Mock(), "highlight_power": lambda text: f"<color>{text}</color>"}
            show_message(None, userdata, msg)
            output = userdata["write"].call_args.args[0]
            self.assertIn("<color>========= MQTT POWER", output)
            self.assertIn(msg.topic, output)
            self.assertIn('Payload: {"power_fault":true}', output)
            self.assertTrue(output.endswith("</color>"))
            handler.assert_called_with(None, userdata, msg)
