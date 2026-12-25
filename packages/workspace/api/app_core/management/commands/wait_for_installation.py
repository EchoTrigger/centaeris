import argparse
import os
import time

from django.core.management.base import BaseCommand, CommandError
from django.db import connections

from app_core.installation import installation_state


class Command(BaseCommand):
    help = "Start a background service only after first installation commits."

    def add_arguments(self, parser):
        parser.add_argument("service", nargs=argparse.REMAINDER)

    def handle(self, *args, **options):
        service = options["service"]
        if service[:1] == ["--"]:
            service = service[1:]
        if not service:
            raise CommandError("Expected a background service")
        while installation_state().status != "complete":
            connections.close_all()
            time.sleep(2)
        connections.close_all()
        os.execvp(service[0], service)
