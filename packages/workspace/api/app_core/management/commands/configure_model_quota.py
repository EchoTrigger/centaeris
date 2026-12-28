"""Apply one UTF-8 Workspace quota change from stdin."""
import json
import sys

from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError

from app_core.model_quotas import configure_model_quota


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate_field")
    return fields


class Command(BaseCommand):
    help = "Create a Workspace token quota or update it by ID using a JSON document on stdin."

    def add_arguments(self, parser):
        parser.allow_abbrev = False
        parser.add_argument("--workspace-id", required=True)
        parser.add_argument("--actor-id", type=int, required=True)

    def handle(self, *args, **options):
        try:
            data = json.loads(sys.stdin.buffer.read().decode("utf-8"), object_pairs_hook=_unique_fields)
            quota_id = configure_model_quota(options["workspace_id"], options["actor_id"], data)
        except PermissionError:
            raise CommandError("model_quota_forbidden") from None
        except (ValueError, RecursionError, OSError, ObjectDoesNotExist, ValidationError):
            raise CommandError("model_quota_invalid_input") from None
        except DatabaseError:
            raise CommandError("model_quota_database_error") from None
        self.stdout.write(json.dumps({"quotaId": quota_id}))
