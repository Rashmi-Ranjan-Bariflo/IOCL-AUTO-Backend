from django.core.management.base import BaseCommand
from django.core.management.color import supports_color
from django.utils.termcolors import make_style

from mqtt.client import run_worker


class Command(BaseCommand):
    help = "Run one MQTT listener for the treatment plant"

    def handle(self, *args, **options):
        color = options["force_color"] or (not options["no_color"] and supports_color())
        try:
            run_worker(
                self.stdout.write,
                highlight_power=make_style(fg="magenta", opts=("bold",)) if color else None,
                highlight_ack=self.style.WARNING,
                highlight_heartbeat=self.style.MIGRATE_HEADING,
            )
        except KeyboardInterrupt:
            self.stdout.write("MQTT worker stopped.")
