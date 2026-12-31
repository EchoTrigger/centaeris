"""Independent maintenance grants bind recorded instances and durable closure."""
import copy
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import User
from django.db import IntegrityError, close_old_connections, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase, override_settings

from .environment_maintenance import MaintenanceError
from .models import SessionEnvironment, Workspace
from .runtime_schema_test_helpers import isolate_runtime_schema
from .testing import create_session, leased_lifecycle_job_fixture


TOKEN = 'maintenance-fixture-' + 'm' * 32


@override_settings(ENVIRONMENT_MAINTENANCE_TOKEN=TOKEN)
class EnvironmentMaintenanceTests(TransactionTestCase):
    serialized_rollback = True

    def setUp(self):
        super().setUp()
        isolate_runtime_schema(self)
        user = User.objects.create_user(username='maintenance-owner')
        self.workspace = Workspace.objects.create(name='Maintenance', createdBy=user)
        self.session = create_session(workspace=self.workspace, owner=user)
        self.environment = self.session.current_environment
        self.instance, self.container = 'instance_' + 'a' * 64, 'b' * 64
        from .environment_profile import bind_environment_profile
        from .test_unified_environment_profile import profile
        bound = bind_environment_profile(self.environment.pk, {'schema': 'workspace.environment_profile.bind.v1',
            'operationId': 'maintenance-profile', 'sessionId': self.session.pk, 'profile': profile()})
        self.profile = bound['profileDigest']
        self.url = f'/internal/environments/{self.environment.pk}/maintenance-authorizations'
        self.body = {'schema': 'workspace.environment_maintenance.issue.v1',
            'operationId': 'prepare', 'controllerPurpose': 'execute', 'expectedControllerEpoch': 0,
            'request': {'program': '/bin/true', 'args': [], 'cwd': '/app', 'timeoutMs': 1000}}
        with connection.cursor() as cursor:
            cursor.execute('CREATE SCHEMA IF NOT EXISTS runtime')
            cursor.execute('CREATE TABLE runtime.execution_instances(execution_id text PRIMARY KEY, '
                'allocation_execution_id text, instance_id text, environment_id text, session_id text, '
                'host_id text, image_digest text, profile_digest text, allocation_mode text)')
            cursor.execute('CREATE TABLE runtime.resident_sandboxes(execution_id text PRIMARY KEY, '
                'instance_id text, environment_id text, host_id text, workspace_id text, '
                "container_id text, state text, allocation_mode text DEFAULT 'retained')")
            cursor.execute('CREATE TABLE runtime.environment_retirements(environment_id text PRIMARY KEY, state text)')
            cursor.execute('CREATE TABLE runtime.environment_maintenance_completions('
                'operation_id text PRIMARY KEY, environment_id text, instance_id text, container_id text, '
                'profile_digest text, controller_epoch bigint, controller_lease_digest text, '
                'request_digest text, completion_json text, recorded_at_ms bigint)')
            cursor.execute('INSERT INTO runtime.execution_instances VALUES '
                "('origin','origin',%s,%s,%s,'host','sha256:image',%s,'retained')",
                [self.instance, self.environment.pk, self.session.pk, self.profile])
            cursor.execute('INSERT INTO runtime.resident_sandboxes(execution_id,instance_id,environment_id,host_id,workspace_id,container_id,state) VALUES '
                "('origin',%s,%s,'host',%s,%s,'resident')",
                [self.instance, self.environment.pk, self.workspace.pk, self.container])

    def issue(self, body=None):
        from .environment_maintenance import issue_maintenance_authorization
        return issue_maintenance_authorization(self.environment.pk, self.body if body is None else body)

    def release(self, grant):
        from .environment_maintenance import release_maintenance_operation
        return release_maintenance_operation(self.environment.pk, "prepare", {
            'schema': 'workspace.environment_maintenance.release.v1',
            'controllerEpoch': grant['payload']['controllerEpoch'],
            'controllerLeaseDigest': grant['payload']['controllerLeaseDigest'],
        })

    def complete(self, grant, **changes):
        payload = grant['payload']
        row = {'operation_id': 'prepare', 'environment_id': self.environment.pk,
            'instance_id': self.instance, 'container_id': self.container, 'profile_digest': self.profile,
            'controller_epoch': payload['controllerEpoch'],
            'controller_lease_digest': payload['controllerLeaseDigest'],
            'request_digest': payload['requestDigest'],
            'completion_json': json.dumps({'kind': 'operationEnded', 'taskIds': ['task-one'], 'cleanupComplete': True}),
            'recorded_at_ms': 1, **changes}
        with connection.cursor() as cursor:
            cursor.execute('INSERT INTO runtime.environment_maintenance_completions VALUES('
                + ','.join(['%s'] * len(row)) + ')', list(row.values()))

    def test_retired_endpoint_rejects_tokens_and_callers_cannot_select_signed_target(self):
        for token in (None, '', 'wrong', '\u2603', settings.INTERNAL_API_TOKEN):
            with self.subTest(token=token):
                headers = {} if token is None else {'HTTP_X_ENVIRONMENT_MAINTENANCE_TOKEN': token}
                self.assertEqual(self.client.post(self.url, self.body, content_type="application/json", **headers).status_code, 404)
        for extra in ({'instanceId': self.instance}, {'profileDigest': self.profile},
                      {'expiresAtMs': 1}, {'payload': {}}, {'leaseOwner': 'caller'}):
            with self.subTest(extra=extra):
                with self.assertRaises(MaintenanceError) as failure:
                    self.issue(self.body | extra)
                self.assertEqual(failure.exception.status, 400)

    def test_issuer_binds_recorded_ordinary_instance_and_replays_original_signature(self):
        grant = self.issue()
        payload = grant['payload']
        self.assertEqual(payload['profileDigest'], self.profile)
        self.assertEqual(payload['containerId'], self.container)
        self.assertEqual(payload['controllerOwner'], {'kind': 'maintenanceOperation', 'operationId': 'prepare'})
        self.assertNotIn('agentRunId', payload)
        self.assertEqual(self.issue(), grant)
        changed = copy.deepcopy(self.body)
        changed['request']['program'] = '/bin/false'
        with self.assertRaises(MaintenanceError) as failure:
            self.issue(changed)
        self.assertEqual(failure.exception.status, 409)
        from .models import AgentRun, EnvironmentMaintenanceGrant
        self.assertFalse(AgentRun.objects.exists())
        self.assertEqual(EnvironmentMaintenanceGrant.objects.count(), 1)
        self.environment.refresh_from_db()
        self.assertIsNone(self.environment.controller_run_id)
        self.assertEqual(self.environment.controller_maintenance_operation_id, 'prepare')
        self.assertFalse(self.environment.controller_released)

    def test_command_deadline_covers_timeout_and_cleanup_without_extending_exact_replay(self):
        request = self.body | {'request': self.body['request'] | {'timeoutMs': 3_600_000}}
        with patch('app_core.environment_maintenance._now_ms', return_value=1000):
            grant = self.issue(request)
        self.assertEqual(grant['payload']['expiresAtMs'], 1000 + 3_600_000 + 30_000)
        with patch('app_core.environment_maintenance._now_ms', return_value=9_999_999):
            self.assertEqual(self.issue(request), grant)

    def test_invalid_command_timeout_or_caller_deadline_does_not_acquire(self):
        for timeout in (0, -1, True, 1.5, 3_600_001, None):
            with self.subTest(timeout=timeout):
                request = self.body | {'request': self.body['request'] | {'timeoutMs': timeout}}
                with self.assertRaises(MaintenanceError) as failure:
                    self.issue(request)
                self.assertEqual(failure.exception.status, 400)
        with self.assertRaises(MaintenanceError) as failure:
            self.issue(self.body | {'expiresAtMs': 99999999})
        self.assertEqual(failure.exception.status, 400)
        self.environment.refresh_from_db()
        self.assertEqual(self.environment.controller_epoch, 0)

    def test_unknown_missing_or_retiring_allocation_never_gets_a_grant(self):
        with connection.cursor() as cursor:
            cursor.execute("UPDATE runtime.resident_sandboxes SET state='reserved'")
        with self.assertRaises(MaintenanceError) as failure:
            self.issue()
        self.assertEqual(failure.exception.status, 409)

        with connection.cursor() as cursor:
            cursor.execute("UPDATE runtime.resident_sandboxes SET state='resident',container_id=NULL")
        with self.assertRaises(MaintenanceError) as failure:
            self.issue()
        self.assertEqual(failure.exception.status, 409)
        with connection.cursor() as cursor:
            cursor.execute('UPDATE runtime.resident_sandboxes SET container_id=%s', [self.container])
            cursor.execute("INSERT INTO runtime.environment_retirements VALUES(%s,'pending')", [self.environment.pk])
        with self.assertRaises(MaintenanceError) as failure:
            self.issue()
        self.assertEqual(failure.exception.status, 409)

    def test_physical_instance_with_a_different_profile_is_never_reauthorized(self):
        with connection.cursor() as cursor:
            cursor.execute('UPDATE runtime.execution_instances SET profile_digest=%s', ['sha256:' + 'c' * 64])
        with self.assertRaises(MaintenanceError) as failure:
            self.issue()
        self.assertEqual((failure.exception.status, failure.exception.code), (409, 'maintenance_allocation_profile_mismatch'))

    def test_ambiguous_allocation_origins_are_not_signed(self):
        with connection.cursor() as cursor:
            cursor.execute("INSERT INTO runtime.execution_instances SELECT 'other','other',%s,"
                'environment_id,session_id,host_id,image_digest,profile_digest,allocation_mode '
                "FROM runtime.execution_instances WHERE execution_id='origin'", ['instance_' + 'd' * 64])
        with self.assertRaises(MaintenanceError) as failure:
            self.issue()
        self.assertEqual(failure.exception.status, 409)

    def test_expired_execute_never_restarts_and_cleanup_keeps_append_only_grants(self):
        original = self.issue()
        from .models import EnvironmentMaintenanceGrant
        with patch('app_core.environment_maintenance._now_ms', return_value=original['payload']['expiresAtMs'] + 1):
            self.assertEqual(self.issue(), original)
            blocked = self.body | {'operationId': 'another', 'expectedControllerEpoch': 1}
            with self.assertRaises(MaintenanceError) as failure:
                self.issue(blocked)
            self.assertEqual(failure.exception.status, 409)
            cleanup = self.issue(self.body | {'controllerPurpose': 'cleanup', 'expectedControllerEpoch': 1})
            current = cleanup
            self.assertEqual(current['payload']['controllerPurpose'], 'cleanup')
            self.assertEqual(current['payload']['controllerEpoch'], 2)
            self.assertEqual(current['payload']['requestDigest'], original['payload']['requestDigest'])
            self.assertEqual(self.issue(self.body | {'controllerPurpose': 'cleanup', 'expectedControllerEpoch': 1}), current)
        self.assertEqual(EnvironmentMaintenanceGrant.objects.count(), 2)
        self.assertEqual(self.issue(), original)
        self.assertEqual(EnvironmentMaintenanceGrant.objects.order_by('controller_epoch').first().payload, original['payload'])

    def test_release_requires_exact_runtime_completion_and_replays_after_next_owner(self):
        grant = self.issue()
        with self.assertRaises(MaintenanceError) as failure:
            self.release(grant)
        self.assertEqual(failure.exception.status, 409)
        self.environment.refresh_from_db()
        self.assertFalse(self.environment.controller_released)
        self.complete(grant)
        released = self.release(grant)
        self.assertTrue(released['released'])
        self.assertTrue(self.issue(self.body | {'operationId': 'next', 'expectedControllerEpoch': 1}))
        self.assertEqual(self.release(grant), released)

    def test_existing_completion_prevents_cleanup_epoch_renewal_after_expiry(self):
        grant = self.issue()
        self.complete(grant)
        with patch('app_core.environment_maintenance._now_ms', return_value=grant['payload']['expiresAtMs'] + 1):
            with self.assertRaises(MaintenanceError) as failure:
                self.issue(self.body | {'controllerPurpose': 'cleanup', 'expectedControllerEpoch': 1})
        self.assertEqual((failure.exception.status, failure.exception.code), (409, 'maintenance_completion_available'))
        self.environment.refresh_from_db()
        self.assertEqual(self.environment.controller_epoch, 1)
        self.assertTrue(self.release(grant))

    def test_conflicting_completion_cannot_be_replaced_by_a_cleanup_epoch(self):
        grant = self.issue()
        self.complete(grant, container_id='f' * 64)
        with patch('app_core.environment_maintenance._now_ms', return_value=grant['payload']['expiresAtMs'] + 1):
            with self.assertRaises(MaintenanceError) as failure:
                self.issue(self.body | {'controllerPurpose': 'cleanup', 'expectedControllerEpoch': 1})
        self.assertEqual((failure.exception.status, failure.exception.code), (409, 'maintenance_completion_conflict'))
        self.environment.refresh_from_db()
        self.assertEqual(self.environment.controller_epoch, 1)
        with self.assertRaises(MaintenanceError) as failure:
            self.release(grant)
        self.assertEqual(failure.exception.status, 409)

    def test_mismatched_or_incomplete_runtime_receipt_does_not_release(self):
        grant = self.issue()
        for change in ({'container_id': 'f' * 64}, {'controller_epoch': 2},
                       {'completion_json': json.dumps({'kind': 'operationEnded', 'taskIds': [], 'cleanupComplete': False})}):
            with self.subTest(change=change):
                self.complete(grant, **change)
                with self.assertRaises(MaintenanceError) as failure:
                    self.release(grant)
                self.assertEqual(failure.exception.status, 409)
                with connection.cursor() as cursor:
                    cursor.execute('DELETE FROM runtime.environment_maintenance_completions')

    def test_concurrent_distinct_operations_have_only_one_controller(self):
        barrier = Barrier(2)
        def acquire(operation):
            close_old_connections()
            try:
                from .environment_maintenance import issue_maintenance_authorization
                barrier.wait(timeout=5)
                try:
                    return issue_maintenance_authorization(self.environment.pk,
                        self.body | {'operationId': operation})
                except ValueError:
                    return None
            finally:
                close_old_connections()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(acquire, ('one', 'two')))
        self.assertEqual(sum(row is not None for row in results), 1)

    def test_maintenance_authority_cannot_escape_an_outer_transaction(self):
        with transaction.atomic():
            from .environment_maintenance import issue_maintenance_authorization
            with self.assertRaisesRegex(RuntimeError, 'outermost'):
                issue_maintenance_authorization(self.environment.pk, self.body)

    def run_fixture(self):
        from .agent_run_authorization_factory import create_agent_run_authorization
        from .models import AgentRun, ModelConfig
        self.workspace.members.add(self.session.owner)
        run = AgentRun.objects.create(workspace=self.workspace, session=self.session, user=self.session.owner,
            modelConfig=ModelConfig.objects.create(displayName='Maintenance fencing'), prompt='next', status='running')
        create_agent_run_authorization(run, image_digest='sha256:' + 'e' * 64)
        lease_owner = leased_lifecycle_job_fixture(self, run, isolate_schema=False)
        return run, lease_owner

    def test_run_fixture_preserves_named_lease_fields_with_a_different_column_order(self):
        with connection.cursor() as cursor:
            cursor.execute('CREATE TABLE runtime.runtime_jobs(job_id text PRIMARY KEY,job_kind text,status text,'
                "lease_owner text,lease_purpose text NOT NULL DEFAULT 'execute',lease_expires_at_ms bigint,idempotency_key text,"
                'session_id text,payload_ref text)')
        run, lease_owner = self.run_fixture()
        job = f'agent_run.lifecycle:{run.pk}'
        with connection.cursor() as cursor:
            cursor.execute('SELECT lease_owner,lease_purpose,idempotency_key,session_id,payload_ref,'
                'lease_expires_at_ms>(EXTRACT(EPOCH FROM clock_timestamp())*1000)::bigint '
                'FROM runtime.runtime_jobs WHERE job_id=%s', [job])
            self.assertEqual(cursor.fetchone(), (lease_owner, 'execute', f'{job}:{run.authorization.digest}',
                self.session.pk, f'record:agent_run:{run.pk}', True))

    def test_run_and_maintenance_controllers_are_mutually_exclusive(self):
        grant = self.issue()
        run, lease_owner = self.run_fixture()
        from .environment_lifecycle import acquire_environment_controller
        with self.assertRaisesRegex(ValueError, 'owned'):
            acquire_environment_controller(run.pk, lease_owner)
        with transaction.atomic(), self.assertRaises(IntegrityError):
            SessionEnvironment.objects.filter(pk=self.environment.pk).update(controller_run=run)
        self.complete(grant)
        self.assertTrue(self.release(grant))
        authority = acquire_environment_controller(run.pk, lease_owner)
        self.environment.refresh_from_db()
        self.assertIsNone(self.environment.controller_maintenance_operation_id)
        self.assertEqual(self.environment.controller_run_id, run.pk)
        with self.assertRaises(MaintenanceError) as failure:
            self.issue(self.body | {'operationId': 'next', 'expectedControllerEpoch': authority['controllerEpoch']})
        self.assertEqual(failure.exception.status, 409)

    def test_forward_migration_preserves_existing_run_controller(self):
        from .migration_testing import isolated_migration_database
        from .test_environment_network_migration import EnvironmentNetworkMigrationTests
        helper = EnvironmentNetworkMigrationTests()
        previous = [('app_core', '0021_environment_network')]
        current = [('app_core', '0022_environment_maintenance_authority')]
        with isolated_migration_database(previous) as database:
            fixture = helper.fixture(database, previous)
            session, environment = helper.session(database, fixture)
            run, _ = helper.run_and_grant(fixture, session, environment, 1)
            fixture.manager('SessionEnvironment').filter(pk=environment.pk).update(controller_run_id=run.pk,
                controller_epoch=7, controller_lease_owner='worker-original', controller_purpose='execute', controller_released=False)
            MigrationExecutor(database).migrate(current)
            state = MigrationExecutor(database).loader.project_state(current).apps
            converted = state.get_model('app_core', 'SessionEnvironment').objects.using(database.alias).get(pk=environment.pk)
            self.assertEqual((converted.controller_run_id, converted.controller_epoch, converted.controller_lease_owner,
                converted.controller_purpose, converted.controller_released), (run.pk, 7, 'worker-original', 'execute', False))
            self.assertIsNone(converted.controller_maintenance_operation_id)

    def test_authority_history_prevents_reverse_migration(self):
        from .migration_testing import isolated_migration_database
        from .test_environment_network_migration import EnvironmentNetworkMigrationTests
        current = [('app_core', '0022_environment_maintenance_authority')]
        helper = EnvironmentNetworkMigrationTests()
        with isolated_migration_database(current) as database:
            fixture = helper.fixture(database, current)
            session, environment = helper.session(database, fixture)
            fixture.manager('EnvironmentMaintenanceOperation').create(operation_id='historical', workspace_id=fixture.workspace.pk,
                session_id=session.pk, environment_id=environment.pk, instance_id=self.instance, container_id=self.container,
                host_id='host', allocation_execution_id='origin', profile_digest=self.profile,
                request={'program': '/bin/true'}, request_digest='sha256:' + 'a' * 64)
            with self.assertRaisesRegex(RuntimeError, 'requires_forward_migration'):
                MigrationExecutor(database).migrate([('app_core', '0021_environment_network')])

    def test_original_request_and_grants_cannot_be_replaced(self):
        original = self.issue()
        from .models import EnvironmentMaintenanceGrant, EnvironmentMaintenanceOperation
        grant = EnvironmentMaintenanceGrant.objects.get(controller_epoch=1)
        grant.signature = 'changed'
        with self.assertRaisesRegex(ValueError, 'immutable'):
            grant.save()
        operation = EnvironmentMaintenanceOperation.objects.get(pk='prepare')
        operation.request = {'operation': 'changed'}
        with self.assertRaisesRegex(ValueError, 'immutable'):
            operation.save()
        values = {field.attname: getattr(operation, field.attname) for field in operation._meta.concrete_fields}
        with transaction.atomic(), self.assertRaises((IntegrityError, ValueError)):
            EnvironmentMaintenanceOperation(**values).save()
        self.assertEqual(EnvironmentMaintenanceGrant.objects.get(controller_epoch=1).signature, original['signature'])

