import re
import sys

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from app_core.installation import issue_token


class Command(BaseCommand):
    help = "Register the SHA-256 digest of a locally issued installation token."

    def add_arguments(self, parser):
        parser.add_argument("--rotate", action="store_true")

    def handle(self, *args, **options):
        if settings.INSTALL_MODE != "web":
            raise CommandError("Web installation is disabled")
        line = sys.stdin.read(66)
        if not re.fullmatch(r"[0-9a-f]{64}\n", line):
            raise CommandError("Expected a single lowercase SHA-256 digest")
        return issue_token(line[:-1], rotate=options["rotate"])
