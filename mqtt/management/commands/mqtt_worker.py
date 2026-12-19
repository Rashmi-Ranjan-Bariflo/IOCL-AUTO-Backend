from django.core.management.base import BaseCommand

from mqtt.client import run_worker


class Command(BaseCommand):
    help = "Run one MQTT listener for the treatment plant"

    def handle(self, *args, **options):
        try:
            run_worker(self.stdout.write)
        except KeyboardInterrupt:
            self.stdout.write("MQTT worker stopped.")
