"""Real PostgreSQL coverage for short, compatible controller authorization locks."""
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from threading import Event
from unittest.mock import patch

from django.db import DatabaseError, close_old_connections, connection, transaction
from django.test import TransactionTestCase
from django.utils import timezone

from .agent_run_authorization_factory import create_agent_run_authorization
from .environment_lifecycle import (
    EnvironmentControllerBusy,
    acquire_environment_cleanup_controller,
    acquire_environment_controller,
    release_environment_controller,
    read_control_authorization,
    project_run_for_environment_cleanup,
)
from .models import AgentRun, AgentRunEnvironmentRelease, SessionEnvironment, Workspace, WorkspaceMembership
from .test_execution_publication_fencing import ExecutionPublicationFixture
from .testing import create_session
from .session_event import project_committed_agent_run


class EnvironmentControllerContentionTests(ExecutionPublicationFixture, TransactionTestCase):
    serialized_rollback = True

    def state(self):
        environment = SessionEnvironment.objects.filter(pk=self.run.environment_id).values(
            'controller_epoch', 'controller_run_id', 'controller_maintenance_operation_id',
            'controller_lease_owner', 'controller_released', 'controller_purpose').get()
        return environment, AgentRunEnvironmentRelease.objects.filter(agent_run_id=self.run.pk).count()

    @staticmethod
    def independently(operation):
        close_old_connections()
        try:
            with connection.cursor() as cursor:
                cursor.execute('SHOW lock_timeout')
                if cursor.fetchone()[0] != '0':
                    raise AssertionError('contention coverage requires the production default lock_timeout=0')
            return operation()
        finally:
            connection.close()

    def while_locked(self, statements, operation):
        # Release the holder before joining a stalled contender, so regressions
        # fail boundedly without leaving a blocked thread or test transaction.
        timed_out = False
        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic(), connection.cursor() as cursor:
                for sql, params in statements:
                    cursor.execute(sql, params)
                future = pool.submit(self.independently, operation)
                try:
                    result = future.result(timeout=2)
                except FutureTimeout:
                    timed_out = True
            if timed_out:
                future.result(timeout=10)
                self.fail('controller operation waited for the holder instead of completing while it remained locked')
        return result

    def lock_stages(self):
        return [
            ('workspace', 'app_core_workspace', 'id', self.run.workspace_id),
            ('membership', 'app_core_workspacemembership', 'id', self.run.membership_ref),
            ('session', 'app_core_session', 'id', self.run.session_id),
            ('environment', 'app_core_sessionenvironment', 'id', self.run.environment_id),
            ('run', 'app_core_agentrun', 'id', self.run.pk),
            ('grant', 'app_core_agentrunauthorization', 'agent_run_id', self.run.pk),
            ('job', 'runtime.runtime_jobs', 'job_id', self.job_id),
        ]

    def busy_result(self, operation):
        try:
            return operation()
        except EnvironmentControllerBusy as error:
            return str(error)

    def cleanup_authority(self):
        AgentRun.objects.filter(pk=self.run.pk).update(
            status='cancelled', preAdmissionCancelledAt=timezone.now())
        return acquire_environment_cleanup_controller(self.run.pk, self.owner)

    def test_suspension_fences_execution_but_keeps_cleanup_available(self):
        member = WorkspaceMembership.all_objects.filter(pk=self.run.membership_ref)
        member.update(suspended_at=self.run.createdAt, revoked_at=self.run.createdAt)
        with self.assertRaisesRegex(ValueError, "environment_controller_membership_invalid"):
            acquire_environment_controller(self.run.pk, self.owner)
        member.update(suspended_at=None)
        with self.assertRaisesRegex(ValueError, "environment_controller_membership_invalid"):
            acquire_environment_controller(self.run.pk, self.owner)
        self.assertEqual(self.cleanup_authority()["controllerEpoch"], 1)

    def test_every_authority_lock_is_bounded_and_cannot_commit_an_epoch(self):
        before = self.state()
        for stage, table, key, identity in self.lock_stages():
            with self.subTest(stage=stage):
                before = self.state()
                result = self.while_locked([(f'SELECT {key} FROM {table} WHERE {key}=%s FOR UPDATE', [identity])],
                    lambda: self.busy_result(lambda: acquire_environment_controller(self.run.pk, self.owner)))
                self.assertEqual(result, 'environment_controller_busy')
                self.assertEqual(self.state(), before)
        self.assertEqual(acquire_environment_controller(self.run.pk, self.owner)['controllerEpoch'], 1)

    def test_every_release_lock_is_bounded_and_cannot_commit_a_receipt(self):
        authority = self.cleanup_authority()
        before = self.state()
        for stage, table, key, identity in self.lock_stages():
            with self.subTest(stage=stage):
                before = self.state()
                result = self.while_locked([(f'SELECT {key} FROM {table} WHERE {key}=%s FOR UPDATE', [identity])],
                    lambda: self.busy_result(lambda: release_environment_controller(
                        self.run.pk, authority['controllerEpoch'], self.owner)))
                self.assertEqual(result, 'environment_controller_busy')
                self.assertEqual(self.state(), before)
        self.assertTrue(release_environment_controller(self.run.pk, authority['controllerEpoch'], self.owner)['released'])

    def test_another_session_can_resolve_while_runtime_holds_shared_authorization(self):
        session = create_session(workspace=self.run.workspace, owner=self.run.user)
        run = AgentRun.objects.create(workspace=self.run.workspace, session=session,
            user=self.run.user, modelConfig=self.run.modelConfig, prompt='independent session', status='running')
        authorization = create_agent_run_authorization(run, image_digest='sha256:' + 'a' * 64)
        job = 'agent_run.lifecycle:' + run.pk
        with connection.cursor() as cursor:
            cursor.execute('INSERT INTO runtime.runtime_jobs(job_id,job_kind,status,lease_owner,lease_expires_at_ms,'
                'idempotency_key,session_id,payload_ref) VALUES(%s,\'agent_run.lifecycle\',\'running\',%s,'
                '(EXTRACT(EPOCH FROM clock_timestamp())*1000)::bigint+60000,%s,%s,%s)',
                [job, self.owner, job + ':' + authorization.digest, session.pk, 'record:agent_run:' + run.pk])
        def remove_job():
            with connection.cursor() as cursor:
                cursor.execute('DELETE FROM runtime.runtime_jobs WHERE job_id=%s', [job])
        self.addCleanup(remove_job)
        self.assertEqual(run.membership_ref, self.run.membership_ref)
        statements = [(f'SELECT {key} FROM {table} WHERE {key}=%s FOR SHARE', [identity])
            for _, table, key, identity in self.lock_stages()]
        authority = self.while_locked(statements, lambda: acquire_environment_controller(run.pk, self.owner))
        self.assertEqual(authority['controllerEpoch'], 1)
        self.assertEqual(authority['controllerId'], run.pk)
        self.assertEqual(self.state()[0]['controller_epoch'], 0)

    def test_control_lease_reads_original_grant_without_taking_control(self):
        before = self.state()
        with self.assertRaisesMessage(ValueError, 'environment_controller_lease_rejected'):
            read_control_authorization(self.run.pk, self.owner)
        with connection.cursor() as cursor:
            cursor.execute("UPDATE runtime.runtime_jobs SET lease_purpose='control' WHERE job_id=%s", [self.job_id])
        job_lock = [('SELECT job_id FROM runtime.runtime_jobs WHERE job_id=%s FOR UPDATE', [self.job_id])]
        result = self.while_locked(job_lock, lambda: self.busy_result(
            lambda: read_control_authorization(self.run.pk, self.owner)))
        self.assertEqual(result, 'environment_controller_busy')
        actual = read_control_authorization(self.run.pk, self.owner)
        self.assertEqual(actual['authorization'], self.authorization.payload)
        self.assertEqual(actual['authorizationSignature'], self.authorization.signature)
        self.assertEqual(actual['authorizationDigest'], self.authorization.digest)
        self.assertEqual(self.state(), before)

    def test_projection_contention_returns_busy_without_mutation(self):
        AgentRun.objects.filter(pk=self.run.pk).update(preAdmissionCancelledAt=timezone.now())
        before = self.state()
        for stage, table, key, identity in self.lock_stages():
            with self.subTest(stage=stage):
                result = self.while_locked([(f'SELECT {key} FROM {table} WHERE {key}=%s FOR UPDATE', [identity])],
                    lambda: self.busy_result(lambda: project_run_for_environment_cleanup(
                        self.run.pk, self.owner, project_committed_agent_run)))
                self.assertEqual(result, 'environment_controller_busy')
                self.run.refresh_from_db()
                self.assertEqual(self.run.status, 'running')
                self.assertIsNone(self.run.completedAt)
                self.assertEqual(self.state(), before)

    def test_non_contention_database_errors_propagate_and_roll_back(self):
        before = self.state()

        def database_failure(*args, **kwargs):
            with connection.cursor() as cursor:
                cursor.execute('SELECT 1 / 0')

        with patch('app_core.environment_lifecycle.require_durable_commit', side_effect=database_failure):
            with self.assertRaises(DatabaseError) as raised:
                acquire_environment_controller(self.run.pk, self.owner)
        self.assertEqual(raised.exception.__cause__.sqlstate, '22012')
        self.assertEqual(self.state(), before)
        AgentRun.objects.filter(pk=self.run.pk).update(preAdmissionCancelledAt=timezone.now())

        def project_then_fail(run):
            self.assertEqual(project_committed_agent_run(run).status, 'cancelled')
            database_failure()

        with self.assertRaises(DatabaseError) as raised:
            project_run_for_environment_cleanup(self.run.pk, self.owner, project_then_fail)
        self.assertEqual(raised.exception.__cause__.sqlstate, '22012')
        self.run.refresh_from_db()
        self.assertEqual(self.run.status, 'running')
        self.assertIsNone(self.run.completedAt)
        self.assertEqual(self.state(), before)

    def test_shared_authorization_blocks_non_key_status_and_role_updates(self):
        from .environment_lifecycle import _authority
        locked, release = Event(), Event()
        def pause_authority(environment):
            locked.set()
            if not release.wait(10):
                raise AssertionError('test did not release controller transaction')
            return _authority(environment)
        with patch('app_core.environment_lifecycle._authority', side_effect=pause_authority):
            with ThreadPoolExecutor(max_workers=1) as pool:
                contender = pool.submit(self.independently,
                    lambda: acquire_environment_controller(self.run.pk, self.owner))
                try:
                    self.assertTrue(locked.wait(5))
                    for model, identity, changes in [
                        (Workspace, self.run.workspace_id, {'status': 'inactive'}),
                        (WorkspaceMembership, self.run.membership_ref, {'role': 'admin'}),
                    ]:
                        with self.subTest(model=model.__name__):
                            with self.assertRaises(DatabaseError) as raised:
                                with transaction.atomic(), connection.cursor() as cursor:
                                    cursor.execute("SET LOCAL lock_timeout='200ms'")
                                    model.objects.filter(pk=identity).update(**changes)
                            self.assertEqual(raised.exception.__cause__.sqlstate, '55P03')
                finally:
                    release.set()
                    contender.result(timeout=10)
        Workspace.objects.filter(pk=self.run.workspace_id).update(status='inactive')
        with self.assertRaisesRegex(ValueError, 'environment_controller_membership_invalid'):
            acquire_environment_controller(self.run.pk, self.owner)
