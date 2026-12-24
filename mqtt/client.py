import time

import paho.mqtt.client as mqtt
from django.conf import settings
from django.core.management.base import CommandError

from treatment.models import Run, Stage
from treatment.process import finish

from .handlers import on_message, reconcile_completed_run
from .publisher import tick
from .topics import ACK, HEARTBEAT, POWER_TOPICS, SUBSCRIPTION_TOPICS

HIGHLIGHTED_HEARTBEATS = {
    HEARTBEAT.replace("+", c)
    for c in ("Controller001", "Controller003", "Controller004", "Controller005")
}


def reset_connection():
    Stage.objects.update(last_alive=None, status_at=None)
    run = Run.objects.filter(active=True).first()
    if run and run.state != "INTERRUPTED" and not reconcile_completed_run(run):
        finish(
            run,
            "INTERRUPTED",
            "MQTT worker disconnected or restarted. Check plant locally.",
        )


def on_connect(client, userdata, flags, reason_code, properties):
    if reason_code.is_failure:
        raise CommandError(f"MQTT connection failed: {reason_code}")
    userdata["write"]("MQTT connected. Requesting subscriptions...")
    userdata["pending"].clear()
    for topic in SUBSCRIPTION_TOPICS:
        result, mid = client.subscribe(topic, qos=1)
        if result != mqtt.MQTT_ERR_SUCCESS:
            raise CommandError(
                f"Cannot subscribe to {topic}: {mqtt.error_string(result)}"
            )
        userdata["pending"][mid] = topic


def on_subscribe(client, userdata, mid, reason_codes, properties):
    topic = userdata["pending"].pop(mid)
    for code in reason_codes:
        if code.is_failure:
            raise CommandError(f"Subscription rejected for {topic}: {code}")
    userdata["write"](f"Subscribed: {topic}")
    if not userdata["pending"]:
        userdata["write"]("Listening for MQTT messages...")


def show_message(client, userdata, message):
    label = "Ignored retained message" if message.retain else "Received"
    payload = message.payload[:65536].decode("utf-8", errors="backslashreplace")
    # Keep each payload on one line and escape terminal control characters.
    payload = "".join(c if c.isprintable() else repr(c)[1:-1] for c in payload)
    if len(message.payload) > 65536:
        payload += " [truncated]"
    output = f"{label}: {message.topic}\nPayload: {payload}"
    if mqtt.topic_matches_sub(ACK, message.topic):
        output = (
            f"========== MQTT ACK ==========\n{output}\n=============================="
        )
        if userdata.get("highlight_ack"):
            output = userdata["highlight_ack"](output)
    elif message.topic in POWER_TOPICS:
        output = f"========= MQTT POWER =========\n{output}\n=============================="
        if userdata.get("highlight_power"):
            output = userdata["highlight_power"](output)
    elif message.topic in HIGHLIGHTED_HEARTBEATS:
        output = (
            f"======= MQTT HEARTBEAT =======\n{output}\n=============================="
        )
        if userdata.get("highlight_heartbeat"):
            output = userdata["highlight_heartbeat"](output)
    userdata["write"](f"\n{output}")
    on_message(client, userdata, message)


def run_worker(write=print, highlight_ack=None, highlight_heartbeat=None, highlight_power=None):
    if not settings.MQTT_BROKER:
        raise CommandError("Set MQTT_BROKER in .env first")
    client = mqtt.Client(
        mqtt.CallbackAPIVersion.VERSION2,
        client_id=settings.MQTT_CLIENT_ID,
        userdata={
            "write": write,
            "pending": {},
            "highlight_ack": highlight_ack,
            "highlight_power": highlight_power,
            "highlight_heartbeat": highlight_heartbeat,
        },
    )
    client.on_connect = on_connect
    client.on_subscribe = on_subscribe
    client.on_message = show_message
    if settings.MQTT_TLS:
        client.tls_set()
    if settings.MQTT_USER:
        client.username_pw_set(settings.MQTT_USER, settings.MQTT_PASSWORD)
    reset_connection()
    try:
        while True:
            try:
                write(f"Connecting to {settings.MQTT_BROKER}:{settings.MQTT_PORT}...")
                client.connect(settings.MQTT_BROKER, settings.MQTT_PORT)
                next_check = 0
                while client.loop(timeout=0.2) == mqtt.MQTT_ERR_SUCCESS:
                    if (
                        client.is_connected()
                        and not client.user_data_get()["pending"]
                        and time.monotonic() >= next_check
                    ):
                        tick(client)
                        next_check = time.monotonic() + 0.5
            except OSError as error:
                write(f"MQTT connection error: {error}")
            write("Disconnected. Retrying in 3 seconds...")
            reset_connection()
            time.sleep(3)
    finally:
        client.disconnect()
        reset_connection()
