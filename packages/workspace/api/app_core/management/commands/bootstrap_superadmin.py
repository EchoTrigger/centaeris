import os

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from app_core.installation import bootstrap, installation_state


class Command(BaseCommand):
    help = "Create or verify the deployment's bootstrap superadmin and default workspace."

    def add_arguments(self, parser):
        parser.add_argument("--if-needed", action="store_true")

    @transaction.atomic
    def handle(self, *args, **options):
        state = installation_state(lock=True)
        if options["if_needed"] and state.status == "complete":
            return
        if settings.INSTALL_MODE == "web" or state.generation:
            raise CommandError("Web installations cannot use automated bootstrap")
        email = required_bootstrap_value("BOOTSTRAP_SUPERADMIN_EMAIL")
        password = required_bootstrap_value("BOOTSTRAP_SUPERADMIN_PASSWORD")
        bootstrap(state, email, password)
        return "Verified bootstrap superadmin and default workspace"


def required_bootstrap_value(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise CommandError(f"Missing required environment variable: {name}")
    if value != value.strip():
        raise CommandError(f"{name} must not contain leading or trailing whitespace")
    return value
