# IOCL AUTO backend

Django 5.2 and Django REST Framework with PostgreSQL and Asia/Kolkata local time.
Project settings live in config and authentication views in user.

## Run locally

From this configured checkout, run

```bash
source env/bin/activate
python manage.py runserver
```

Create an administrator with `python manage.py createsuperuser` to sign in at /admin/.

## Fresh checkout

Use Python 3.12 and run these commands from the repository root.

```bash
python3 -m venv env
source env/bin/activate
python -m pip install -r requirements.txt
(umask 077 && python init_env.py)
# Set DB_USER, DB_PASSWORD and DB_HOST in .env and verify DB_NAME.
python manage.py migrate
python manage.py check
python manage.py test
python manage.py runserver
```

The initializer generates a secret key and writes development defaults to
`.env`. It refuses to overwrite an existing .env. Environment variables
take precedence. Keep .env private. Debug mode and the development server
are for local use only.

## JWT authentication

Use an existing Django account. Send POST bodies as JSON.

| Method | Path | Input | Result |
| --- | --- | --- | --- |
| POST | /user/login/ | `email` and `password` | `user`, `access` and `refresh` |
| POST | /user/refresh/ | `refresh` | New access token |
| POST | /user/logout/ | `refresh` | Revokes the submitted refresh token |

Access tokens expire after 12 hours. Refresh tokens expire after one day.
On logout, discard both tokens on the client. Issued access tokens remain
valid until expiry.

## Treatment monitoring and automatic start

The mqtt/ package contains the broker client (client.py), incoming message
handlers (handlers.py), outgoing commands (publisher.py) and mqtt_worker command.
The treatment/ app owns database models, start checks and HTTP endpoints.

The API and MQTT worker share the same Django database. Run migrations before
starting the server. Set the broker connection values in `.env`. The connection defaults to TLS on port 8883. Leave publishing disabled
during mapping. Run one listener in a separate terminal.

```bash
source env/bin/activate
python manage.py mqtt_worker
```

In Django admin, open Treatment → Stages to review controller IDs. Position
controls display order only. The firmware controls sequencing.

| Stage | MQTT controller |
| --- | --- |
| Waste Water | Controller001 |
| Clean Water | Controller002 |
| Mixing Tank | Controller003 |
| Screening Tank | Controller004 |
| DAF Tank | Controller005 |
| Coagulation | Unassigned |
| Flocculation | Unassigned |

Each stage currently requires a distinct controller. If two processes share a
controller, the payload needs a stage or asset identifier to distinguish them.
Only mapped controllers update the database. The worker listens under
`aquapod/test/+` and ignores retained messages.

* `asset/set` is monitored only for Controller001. The worker
  records JSON commands as ASSET_SET stage logs without executing them or
  changing equipment state. The worker does not subscribe to `alert`.
* `power` stores POWER_STATUS reports for Controller001, Controller003,
  Controller004 and Controller005 in stage logs. Both `/treatment/status/`
  and `/treatment/stages/` include the latest raw `power_status`, receipt time
  `power_status_at` and `power_state`. Device convention maps `power_fault: false`
  to OFF and true to NORMAL regardless of status text. UNKNOWN means no report.
  This last reported state is independent of heartbeat and start permissions.
* `heartbeat` accepts `{"Heartbeat":"ALIVE"}`, plain `ALIVE` or `{"status":"ALIVE"}`. Other status
  values mark the controller offline. The provisional timeout is 30 seconds.
* `status` stores each ASSET_STATUS or MOTOR_STATUS by controller and equipment_code (falling back to MQTT asset_id). Pump, contactor,
  level, fault and timing fields stay in the equipment status. AUTO_STATUS
  updates the controller separately. Offline readings are last known values.
* `ack` records the controller response. An accepted ON from Controller001
  supplies the cycle_id for the run.
* `completion` stores each controller's latest message. Only Controller001's
  `AUTO_CYCLE_COMPLETED` with mode AUTO, state IDLE, reason CYCLE_COMPLETED
  and matching cycle ID closes a running cycle as STOPPED. Motor, stage and
  local completion messages leave the run open. A matching AUTO_CYCLE_FAULT
  interrupts the run and retains the lock.
  Status, ack and completion require a
  controller_id matching the topic, ignoring case.

### Automatic start button integration

Send the login access token in `Authorization: Bearer <access>`.
Poll `GET /treatment/status/` for stages, equipment, blockers and latest_run.
Enable the button only when can_start is true. Grant the operator the
`treatment.start_treatment` permission. POST `{"stage_id": 1}` to
`/treatment/start/` once. HTTP 202 means the worker submitted ON to the MQTT client. HTTP 503 indicates a worker or publishing problem. Check run status before retrying. Wait for RUNNING before
showing the start as acknowledged. HTTP 409 indicates a blocked or duplicate start.

Use the stage ID mapped to Controller001 from `GET /treatment/stages/`.
The API and worker check Controller001's heartbeat and reported faults,
mode and equipment activity. Controller001 sequences all downstream stages
on the device. Downstream heartbeats and mappings do not gate startup.
An accepted Controller001 ACK opens the running cycle. Controller001’s final
cycle completion releases the lock. This state
change records the device report and sends no stop command.
Verify the controller assignments,
timeouts, completion contract and independent plant interlocks before sending
commands. Restart both processes after changing settings.

The worker publishes one non-retained `{"command":"ON"}` message at QoS 0 to
`aquapod/test/Controller001/asset/set`. There is no automatic retry. A lost
connection, fault, missing Controller001 heartbeat during operation or missing ACK after
10 seconds can leave an INTERRUPTED run. This blocks a new start. It does
not stop physical equipment. After verifying the plant is stopped locally,
a superuser can select a RUNNING or INTERRUPTED run in Treatment → Runs
and use the action to clear its state. This closes the run without sending
a command. Superusers can also delete inactive records after confirmation. Missing
completion messages leave a running cycle open.

### Recover after a power outage

After power returns, verify locally that all equipment has stopped.
Send `POST /treatment/recover/` with an empty body, a Bearer token with
`treatment.change_run` permission and the header `X-Confirmed-Stopped: true`.
The server selects the latest run by ID. Avoid automatic retries since a new
run could have started between requests.

Only the latest active RUNNING or INTERRUPTED record can be recovered.
Controller001 must be online and report a fresh AUTO/IDLE state after the
last run update. Resolve equipment blockers before retrying a 409 response.
The API records the operator in run progress, marks the run STOPPED and
releases the lock. It sends no MQTT command. Recheck `can_start` before
requesting a separate start.

### All stages with equipment

Send `GET /treatment/stages/` with `Authorization: Bearer <access>`.
The response contains `stage_count`, total `equipment_count`, and a `stages` array
sorted by position. Each stage includes its own `equipment_count` and an `equipment` array sorted by
equipment code. Stages without equipment return an empty array.
Both the response and each stage include `online_equipment_count`. Equipment
inherits its stage’s `online` flag regardless of power or status freshness.
Stage `current_state` reports the latest fresh AUTO_STATUS step, FAULT,
OFFLINE, UNMAPPED or UNKNOWN. Equipment `current_state` reports a fault,
device state, level or power. Offline or stale equipment reports UNKNOWN.
Freshness uses MQTT_TIMEOUT. The raw `auto_status`, `status` and `power`
fields retain their last reported values.

### Equipment history

In admin, search Equipment events by equipment_code to see ON and OFF changes
with controller, cycle and server receipt time. Equipment and /treatment/status/
show the latest power, last_started_at and last_stopped_at. An initial OFF
establishes the baseline. An initial ON records when Django first observed
the equipment running. Repeated readings do not create new events. Times
are observations and may differ from physical switching times, especially
after a connection gap. A missing heartbeat does not imply an OFF event.

### Process history

Send `GET /treatment/logs/` with `Authorization: Bearer <access>` for the latest
acknowledged run. Use `?run_id=3` for one run or `?cycle_id=2` for the latest
run with that cycle ID. Each stage contains `stage_id`, `stage_name` and `equipment`.
Each equipment entry contains `equipment_code`, `equipment_name` and chronological
`intervals` with `started_at`, `ended_at` and `duration_seconds`.
Stages without recorded activity return an empty equipment array.

* Process duration spans the accepted ON acknowledgement (or run creation
  if the ACK log is absent) through the final Controller001 cycle completion.
  An unfinished run has null duration and a running one includes elapsed_seconds.
* Device completion timing takes precedence over overlapping ON/OFF pairs.
  Device interval endpoints use server receipt times. An unpaired ON leaves
  the interval end and duration null.
