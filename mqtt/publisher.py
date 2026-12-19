from django.utils import timezone

from treatment.models import Run
from treatment.process import finish, start_blockers

from .handlers import reconcile_completed_run
from .topics import START_TOPIC


def tick(client):
    run = Run.objects.select_related("starter").filter(active=True).first()
    if not run or run.state == "INTERRUPTED":
        return
    if reconcile_completed_run(run):
        return
    age = (timezone.now() - run.updated_at).total_seconds()
    if run.state == "QUEUED":
        issues = start_blockers(run.starter)
        if issues or age > 5:
            finish(run, "BLOCKED", "; ".join(issues)[:200] or "Start request expired")
            return
    elif run.starter.controller != "Controller001" or not run.starter.online:
        finish(
            run,
            "INTERRUPTED",
            "Controller001 unmapped or offline. Check plant locally.",
        )
        return
    elif run.state == "WAITING_ACK" and age > 10:
        finish(run, "INTERRUPTED", "No acknowledgement. Check plant locally.")
        return
    else:
        return

    # Claim the request before publishing. Never retry an uncertain start.
    claimed = Run.objects.filter(pk=run.pk, state=run.state, active=True).update(
        state="PUBLISHING", updated_at=timezone.now()
    )
    if not claimed:
        return

    result = client.publish(START_TOPIC, '{"command":"ON"}', qos=0, retain=False)
    if result.rc != 0:
        finish(run, "INTERRUPTED", "Publish failed")
        return

    run.state = "WAITING_ACK"
    run.save(update_fields=["state", "updated_at"])
