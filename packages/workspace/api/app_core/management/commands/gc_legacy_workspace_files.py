from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.db import connection
from django.db.migrations.recorder import MigrationRecorder
from django.utils import timezone

from app_core.workspace_snapshot_gc import collect_workspace_snapshot_gc


class Command(BaseCommand):
    help = "List legacy Workspace files and packs eligible for cleanup after the archive migration."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Remove listed legacy bytes.")
        parser.add_argument("--older-than-seconds", type=int, default=30 * 24 * 60 * 60)

    def handle(self, *args, **options):
        migrated = MigrationRecorder(connection).applied_migrations()
        if ("app_core", "0076_remove_workspace_file_objects") not in migrated:
            raise CommandError("Complete the Workspace snapshot conversion before collecting legacy files.")
        if options["older_than_seconds"] < 0:
            raise CommandError("--older-than-seconds must be nonnegative")
        cutoff = timezone.now() - timedelta(seconds=options["older_than_seconds"])
        report = collect_workspace_snapshot_gc(cutoff, not options["apply"], legacy_files_only=True)
        for state, keys in (("planned", report.planned), ("cleaned", report.cleaned),
                            ("blocked", report.blocked), ("failed", report.failures)):
            for key in keys:
                self.stdout.write(f"{state} {key}")
        if report.failures:
            raise CommandError(f"{len(report.failures)} legacy Workspace files could not be collected")
