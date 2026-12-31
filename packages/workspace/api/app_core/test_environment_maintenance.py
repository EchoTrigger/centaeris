"""Historical controller ownership still blocks an unsafe Workspace upgrade."""
import json
from pathlib import Path

from django.conf import settings
from django.contrib.auth.models import User
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from django.utils import timezone

from .models import EnvironmentMaintenanceGrant, EnvironmentMaintenanceOperation, SessionEnvironment, Workspace
from .runtime_schema_test_helpers import isolate_runtime_schema
from .testing import create_session, leased_lifecycle_job_fixture


class EnvironmentMaintenanceTests(TransactionTestCase):
    serialized_rollback = True

    def setUp(self):
        super().setUp()
        isolate_runtime_schema(self)
        user = User.objects.create_user(username='maintenance-owner')
        self.workspace = Workspace.objects.create(name='Maintenance', createdBy=user)
        self.session = create_session(workspace=self.workspace, owner=user)
        self.environment = self.session.current_environment
        vector = Path(__file__).resolve().parents[4] / 'tests/workspace/fixtures/environment_maintenance_authorization/v1/valid.json'
        self.record = json.loads(vector.read_text(encoding='utf-8'))
        self.instance = self.record['payload']['instanceId']
        self.container = self.record['payload']['containerId']
        self.profile = self.record['payload']['profileDigest']

    def historical_operation(self):
        payload = self.record['payload']
        return EnvironmentMaintenanceOperation.objects.create(
            operation_id=payload['controllerOwner']['operationId'], workspace=self.workspace,
            session=self.session, environment=self.environment, instance_id=self.instance,
            container_id=self.container, host_id='host', allocation_execution_id='origin',
            profile_digest=self.profile, request={'program': '/bin/true'}, request_digest=payload['requestDigest'])

    def test_retired_endpoints_reject_even_previously_accepted_headers(self):
        for endpoint in ('maintenance-authorizations', 'provision-authorizations'):
            url = f'/internal/environments/{self.environment.pk}/{endpoint}'
            for token in (None, '', 'wrong', '\u2603', settings.INTERNAL_API_TOKEN, 'maintenance-fixture-' + 'm' * 32):
                with self.subTest(endpoint=endpoint, token_present=bool(token)):
                    headers = {} if token is None else {'HTTP_X_ENVIRONMENT_MAINTENANCE_TOKEN': token}
                    response = self.client.post(url, {}, content_type='application/json', **headers)
                    self.assertEqual(response.status_code, 404)
        self.assertFalse(EnvironmentMaintenanceOperation.objects.exists())
        self.assertFalse(EnvironmentMaintenanceGrant.objects.exists())

    def test_upgrade_requires_maintenance_to_have_finished(self):
        operation = self.historical_operation()
        with self.assertRaisesRegex(CommandError, 'maintenance=1'):
            call_command('prepare_workspace_worker')
        operation.state = 'released'
        operation.released_at = timezone.now()
        operation.save(update_fields=['state', 'released_at'])
        call_command('prepare_workspace_worker')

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
            cursor.execute('CREATE SCHEMA runtime')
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
        from .environment_lifecycle import acquire_environment_controller

        operation = self.historical_operation()
        SessionEnvironment.objects.filter(pk=self.environment.pk).update(
            controller_maintenance_operation=operation, controller_epoch=1,
            controller_lease_owner='historical-owner', controller_purpose='execute', controller_released=False)
        run, lease_owner = self.run_fixture()
        with self.assertRaisesRegex(ValueError, 'owned'):
            acquire_environment_controller(run.pk, lease_owner)
        with transaction.atomic(), self.assertRaises(IntegrityError):
            SessionEnvironment.objects.filter(pk=self.environment.pk).update(controller_run=run)
        SessionEnvironment.objects.filter(pk=self.environment.pk).update(controller_released=True)
        operation.state = 'released'
        operation.released_at = timezone.now()
        operation.save(update_fields=['state', 'released_at'])
        acquire_environment_controller(run.pk, lease_owner)
        self.environment.refresh_from_db()
        self.assertIsNone(self.environment.controller_maintenance_operation_id)
        self.assertEqual(self.environment.controller_run_id, run.pk)
        with transaction.atomic(), self.assertRaises(IntegrityError):
            SessionEnvironment.objects.filter(pk=self.environment.pk).update(controller_maintenance_operation=operation)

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
        operation = self.historical_operation()
        payload = self.record['payload']
        grant = EnvironmentMaintenanceGrant.objects.create(
            operation=operation, previous_controller_epoch=1, controller_epoch=payload['controllerEpoch'],
            controller_purpose=payload['controllerPurpose'], controller_lease_digest=payload['controllerLeaseDigest'],
            expires_at_ms=payload['expiresAtMs'], payload=payload, signature=self.record['signature'])
        grant.signature = 'changed'
        with self.assertRaisesRegex(ValueError, 'immutable'):
            grant.save()
        operation.request = {'operation': 'changed'}
        with self.assertRaisesRegex(ValueError, 'immutable'):
            operation.save()
        values = {field.attname: getattr(operation, field.attname) for field in operation._meta.concrete_fields}
        with transaction.atomic(), self.assertRaises((IntegrityError, ValueError)):
            EnvironmentMaintenanceOperation(**values).save()
        grant.refresh_from_db()
        self.assertEqual(grant.signature, self.record['signature'])
        self.assertEqual(grant.payload, payload)
