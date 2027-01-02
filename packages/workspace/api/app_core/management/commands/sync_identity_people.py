"""Read one trusted personnel update from standard input."""
import json
import sys

from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError

from app_core.identity_cel_runtime import close_evaluator
from app_core.identity_contract import SsoRejected
from app_core.identity_sync import PersonnelBatch, reconcile_people


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError
    return fields


def _read_batch(stream):
    try:
        raw = stream.read().decode("utf-8")
        # Pydantic accepts repeated JSON keys. Never let the last value decide
        # which provider or personnel status the operator meant.
        fields = json.loads(raw, object_pairs_hook=_unique_fields)
        if not isinstance(fields, dict) or not isinstance(fields.get("observedAt"), str):
            raise ValueError
        return PersonnelBatch.model_validate_json(json.dumps(fields, allow_nan=False))
    except (ValueError, RecursionError, OSError):
        raise CommandError("identity_sync_invalid_input") from None


class Command(BaseCommand):
    help = "Preview one UTF-8 personnel batch from stdin. Use --apply to commit it."

    def add_arguments(self, parser):
        parser.allow_abbrev = False
        parser.add_argument("--apply", action="store_true", help="Commit the personnel update.")
        parser.add_argument("--confirm", help="Pass the confirmation from the matching snapshot preview.")

    def handle(self, *args, **options):
        apply, confirmation = options["apply"], options["confirm"]
        if confirmation is not None and not apply:
            raise CommandError("identity_sync_confirmation_requires_apply")
        batch = _read_batch(sys.stdin.buffer)
        try:
            result = reconcile_people(batch, apply=apply, confirmation=confirmation)
        except SsoRejected as error:
            raise CommandError(error.code) from None
        except DatabaseError:
            # A database exception may include a row, a parameter or a SQL fragment.
            raise CommandError("identity_sync_database_error") from None
        finally:
            close_evaluator()
        self.stdout.write(json.dumps(result, separators=(",", ":")))
