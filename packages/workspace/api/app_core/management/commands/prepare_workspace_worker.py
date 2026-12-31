"""Fence a drained Runtime before starting the Workspace worker.

Run offline after migrations, as the owner of the previous Runtime schema.
Stop writers, rotate the shared database password and internal token, and
disconnect old clients first. The job constraint prevents lease resurrection,
not writes from a privileged holder of the new deployment credentials.
"""
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction

from app_core.models import (
    AgentRun, EnvironmentMaintenanceOperation, SessionEnvironment, WorkspaceSnapshotUpload,
)
from app_core.workspace_chat import sealed_chat_history
from app_core.workspace_run_lease import _admitted


_TERMINAL = ("completed", "failed", "cancelled")
_DRAINED = ("status IN ('succeeded','failed','dead_lettered','cancelled') "
            "AND lease_owner IS NULL AND lease_expires_at_ms IS NULL")
_FENCE = "workspace_runtime_jobs_retired"


def _count(cursor, query):
    cursor.execute("SELECT count(*) FROM " + query)
    return cursor.fetchone()[0]


def _legacy_checks(cursor):
    # Only the legacy Runtime installed these tables. An absent schema is
    # normal on a fresh install. A partial one must not imply a clean drain.
    cursor.execute("SELECT to_regclass('runtime.runtime_jobs')")
    if cursor.fetchone()[0] is None:
        cursor.execute("SELECT EXISTS(SELECT FROM pg_tables WHERE schemaname='runtime')")
        if cursor.fetchone()[0]:
            raise CommandError("workspace_worker_incomplete_runtime_schema")
        return {}
    cursor.execute("LOCK TABLE runtime.runtime_jobs IN ACCESS EXCLUSIVE MODE NOWAIT")
    return {
        "jobs": _count(cursor, "runtime.runtime_jobs WHERE NOT (" + _DRAINED + ")"),
        "questions": _count(cursor, "runtime.question_waiters"),
        "supplements": _count(cursor, "runtime.runtime_turn_supplement_queues "
                              "WHERE accepting=1 OR entries_json::jsonb <> '[]'::jsonb"),
        "claims": _count(cursor, "runtime.resource_claims WHERE expires_at_ms > "
                         "(EXTRACT(EPOCH FROM clock_timestamp())*1000)::bigint"),
        "residents": _count(cursor, "runtime.resident_sandboxes"),
        "prewarm": _count(cursor, "runtime.prewarm_slots"),
        "retirements": _count(cursor, "runtime.environment_retirements WHERE state <> 'destroyed'"),
        "allocations": _count(cursor, """
            runtime.environment_creation_attempts a
            LEFT JOIN runtime.execution_instances i ON i.execution_id=a.allocation_execution_id
              AND i.instance_id=a.instance_id
            WHERE a.state <> 'notDispatched' AND NOT (
                EXISTS(SELECT FROM runtime.agent_run_cleanup_receipts c
                       WHERE c.instance_id=i.instance_id AND c.environment_id=i.environment_id
                         AND c.cleanup_complete AND c.physical_removed)
                OR EXISTS(SELECT FROM runtime.environment_retirements t
                          WHERE t.allocation_execution_id=i.execution_id AND t.instance_id=i.instance_id
                            AND t.environment_id=i.environment_id AND t.state='destroyed')
            )"""),
        "releases": _count(cursor, """
            public.app_core_agentrun r
            WHERE r.allocation_state='legacy' AND r."preAdmissionCancelledAt" IS NULL
              AND NOT EXISTS(
                SELECT FROM runtime.agent_run_cleanup_receipts c
                JOIN public.app_core_agentrunenvironmentrelease p
                  ON p.agent_run_id=c.agent_run_id AND p.environment_id=c.environment_id
                  AND p.authorization_digest=c.authorization_digest AND p.controller_epoch>=c.controller_epoch
                JOIN public.app_core_agentrunauthorization g
                  ON g.agent_run_id=c.agent_run_id AND g.digest=c.authorization_digest
                WHERE c.agent_run_id=r.id AND c.environment_id=r.environment_id AND c.cleanup_complete
            )"""),
    }


def _fence(cursor):
    cursor.execute("SELECT convalidated FROM pg_constraint "
                   "WHERE conrelid='runtime.runtime_jobs'::regclass AND conname=%s", [_FENCE])
    existing = cursor.fetchone()
    if existing is None:
        cursor.execute(f"ALTER TABLE runtime.runtime_jobs ADD CONSTRAINT {_FENCE} CHECK ({_DRAINED})")
    elif not existing[0]:
        raise CommandError("workspace_worker_invalid_runtime_fence")


class Command(BaseCommand):
    help = "Verify historical sessions and fence retired Runtime leases before Worker startup."
    requires_migrations_checks = True

    def handle(self, **options):
        if settings.WORKSPACE_EXECUTOR != "worker" or connection.vendor != "postgresql":
            raise CommandError("workspace_worker_requires_postgres_worker")
        with transaction.atomic(), connection.cursor() as cursor:
            legacy = _legacy_checks(cursor)
            old = AgentRun.objects.filter(allocation_state="legacy")
            history = old.filter(session__purpose="interactive", session__purgedAt__isnull=True)
            ids = history.order_by().values_list("session_id", flat=True).distinct()
            blocked = {
                **legacy,
                "runs": AgentRun.objects.exclude(status__in=_TERMINAL).exclude(
                    pk__in=_admitted(cancelling=True),
                ).count(),
                "controllers": SessionEnvironment.objects.filter(controller_released=False).count(),
                "maintenance": EnvironmentMaintenanceOperation.objects.filter(state="active").count(),
                "uploads": WorkspaceSnapshotUpload.objects.filter(state__in=("streaming", "staged")).count(),
                "missingRuntime": 0 if legacy else old.filter(preAdmissionCancelledAt__isnull=True).count(),
                "history": sum(not sealed_chat_history(pk) for pk in ids.iterator(chunk_size=64)),
            }
            reasons = ", ".join(f"{name}={count}" for name, count in blocked.items() if count)
            if reasons:
                raise CommandError("workspace_worker_requires_drained_runtime " + reasons)
            if legacy:
                _fence(cursor)
        self.stdout.write("workspace_worker_ready")
