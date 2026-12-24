HEARTBEAT = "aquapod/test/+/heartbeat"
STATUS = "aquapod/test/+/status"
ACK = "aquapod/test/+/ack"
COMPLETION = "aquapod/test/+/completion"

START_TOPIC = "aquapod/test/Controller001/asset/set"

POWER_TOPICS = [
    f"aquapod/test/{controller}/power"
    for controller in ("Controller001", "Controller003", "Controller004", "Controller005")
]

SUBSCRIPTION_TOPICS = [HEARTBEAT, STATUS, ACK, COMPLETION, START_TOPIC, *POWER_TOPICS]
