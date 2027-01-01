"""Signed admissions preserve historical environment profiles."""
import copy
from contextlib import nullcontext
import json
from unittest.mock import patch

from django.conf import settings
from django.db import IntegrityError, connection, transaction
from django.test import SimpleTestCase, TransactionTestCase
from django.utils import timezone

from .environment_profile import environment_profile_digest, validate_environment_profile
from .models import AgentRun, Session, SessionEnvironment
from .runtime_contract import (
    authorization_digest, authorization_signature, validate_workspace_admission, workspace_admission_proof,
)
from .test_hosted_operations import OperationFixture

MAINTENANCE = 'test-maintenance-' + 'm' * 32


def profile():
    return {'schema': 'runtime.environment_profile.v1',
            'imageDigest': 'sha256:' + 'b' * 64, 'workspaceRoot': '/app',
            'user': '0:0', 'network': 'publicInternet',
            'resources': {'cpuMilli': 1000, 'memoryBytes': 2 * 1024**3,
                          'pidsLimit': 512, 'workspaceBytes': 64 * 1024**2,
                          'storageBytes': 10 * 1024**3}}


class EnvironmentProfileContractTests(SimpleTestCase):
    def test_one_generic_profile_supports_root_and_regular_user_without_capability_fields(self):
        from pathlib import Path
        root = Path(__file__).resolve().parents[4] / 'tests/workspace/fixtures/agent_run_authorization/v2'
        for name, expected_name in (("valid", "expected"), ("custom", "custom-expected")):
            value = json.loads((root / (name + '.json')).read_text(encoding='utf-8'))
            expected = json.loads((root / (expected_name + '.json')).read_text(encoding='utf-8'))
            self.assertEqual(environment_profile_digest(value['environmentProfile']), expected['profileDigest'])
            self.assertEqual(authorization_digest(value), expected['digest'])
            self.assertEqual(authorization_signature(value, 'test-key'), expected['signature'])

    def test_exact_profile_and_digest(self):
        value = profile()
        validate_environment_profile(value)
        self.assertEqual(environment_profile_digest(value), environment_profile_digest(copy.deepcopy(value)))
        changed = copy.deepcopy(value)
        changed['workspaceRoot'] = '/other'
        self.assertNotEqual(environment_profile_digest(value), environment_profile_digest(changed))

    def test_unknown_fields_unsafe_paths_users_network_and_resources_fail(self):
        mutations = [lambda p: p.update(extra=True),
                     lambda p: p.update(schema='old'),
                     lambda p: p.update(workspaceRoot='relative'),
                     lambda p: p.update(workspaceRoot='/app/../root'),
                     lambda p: p.update(workspaceRoot='/app//nested'),
                     lambda p: p.update(workspaceRoot='/run/centaeris'),
                     lambda p: p.update(workspaceRoot='/app\\bad'),
                     lambda p: p.update(workspaceRoot='/app\x7f'),
                     lambda p: p.update(workspaceRoot='/app\x85'),
                     lambda p: p.update(workspaceRoot='/cafe\u0301'),
                     lambda p: p.update(user='root'),
                     lambda p: p.update(user='00:0'),
                     lambda p: p.update(network='bridge'),
                     lambda p: p['resources'].update(storageBytes=0),
                     lambda p: p['resources'].update(memoryBytes=True),
                     lambda p: p['resources'].update(cpuMilli=2**32),
                     lambda p: p['resources'].update(extra=1)]
        for mutate in mutations:
            value = profile()
            mutate(value)
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_environment_profile(value)


class EnvironmentProfileBindingTests(OperationFixture, TransactionTestCase):
    serialized_rollback = True

    def setUp(self):
        super().setUp()
        if connection.vendor == 'sqlite':
            # SQLite exercises HTTP/binding semantics only; the catalog's PostgreSQL
            # advisory lock is independently covered by the real PG gate.
            for target in ('app_core.http.workspaces.plugin_lifecycle_lock',
                           'app_core.plugin_catalog.plugin_lifecycle_lock',
                           'app_core.agent_run_authorization_factory.plugin_lifecycle_lock'):
                lock = patch(target, side_effect=lambda: nullcontext())
                lock.start()
                self.addCleanup(lock.stop)
        self.session_id = self.create().json()['sessionId']
        self.session = Session.objects.get(pk=self.session_id)
        self.environment = self.session.current_environment
        self.url = f'/internal/environments/{self.environment.pk}/environment-profile'

    def load_historical_profile(self):
        value = profile()
        self.environment.network = value['network']
        self.environment.environment_profile = value
        self.environment.environment_profile_digest = environment_profile_digest(value)
        self.environment.environment_profile_operation_id = 'bind-profile'
        self.environment.environment_profile_bound_at = timezone.now()
        self.environment.save(update_fields=['network', 'environment_profile', 'environment_profile_digest',
            'environment_profile_operation_id', 'environment_profile_bound_at'])

    def test_internal_maintenance_cannot_bind_an_environment(self):
        for token in (None, '', 'wrong', settings.INTERNAL_API_TOKEN, MAINTENANCE):
            headers = {} if token is None else {'HTTP_X_ENVIRONMENT_MAINTENANCE_TOKEN': token}
            response = self.client.post(self.url, {}, content_type='application/json', **headers)
            self.assertEqual(response.status_code, 404)
        self.environment.refresh_from_db()
        self.assertIsNone(self.environment.environment_profile)

    def test_public_message_cannot_select_profile(self):
        response = self.post(self.create_url + f'/{self.session_id}/messages', environmentProfile=profile())
        self.assertEqual(response.status_code, 400, response.content)
        self.assertFalse(AgentRun.objects.exists())

    def test_message_replay_preserves_the_historical_profile_and_defaults(self):
        defaults = copy.deepcopy(self.environment.resource_defaults)
        revision = self.environment.resource_defaults_revision
        self.load_historical_profile()
        target = self.create_url + f'/{self.session_id}/messages'
        accepted = self.post(target)
        self.assertEqual(accepted.status_code, 202, accepted.content)
        replay = self.post(target)
        self.assertEqual(replay.status_code, 202, replay.content)
        self.assertEqual(replay.json(), accepted.json())
        self.assertEqual(AgentRun.objects.filter(session=self.session).count(), 1)
        self.environment.refresh_from_db()
        self.assertEqual(self.environment.environment_profile, profile())
        self.assertEqual(self.environment.environment_profile_digest, environment_profile_digest(profile()))
        self.assertEqual(self.environment.environment_profile_operation_id, 'bind-profile')
        self.assertEqual(self.environment.resource_defaults, defaults)
        self.assertEqual(self.environment.resource_defaults_revision, revision)
        self.assertNotEqual(self.environment.environment_profile['resources'], defaults)

    def test_bound_and_default_environments_have_the_same_authorization_shape(self):
        self.load_historical_profile()
        selected = self.post(self.create_url + f'/{self.session_id}/messages')
        self.assertEqual(selected.status_code, 202, selected.content)
        configured = AgentRun.objects.get(pk=selected.json()['agentRunId']).authorization
        ordinary = self.post(operationId='ordinary')
        self.assertEqual(ordinary.status_code, 202, ordinary.content)
        default = AgentRun.objects.get(pk=ordinary.json()['agentRunId']).authorization
        self.assertIsNone(default.agent_run.environment.environment_profile)
        self.assertEqual(set(configured.payload), set(default.payload))
        self.assertEqual(configured.payload['environmentPolicy'], {key: profile()[key] for key in ('resources', 'network')})
        for grant in (configured, default):
            validate_workspace_admission(grant.agent_run)
            self.assertEqual(workspace_admission_proof(grant.payload), (grant.digest, grant.signature))

    def test_profile_is_reused_by_later_runs_and_lifecycle_can_select_a_new_environment(self):
        self.load_historical_profile()
        target = self.create_url + f'/{self.session_id}/messages'
        first = self.post(target)
        self.assertEqual(first.status_code, 202, first.content)
        from .workspace_run_lease import cancel_workspace_run
        cancel_workspace_run(AgentRun.objects.get(pk=first.json()['agentRunId']))
        second = self.post(target, operationId='second')
        self.assertEqual(second.status_code, 202, second.content)
        self.assertEqual(AgentRun.objects.get(pk=second.json()['agentRunId']).authorization.payload['environmentPolicy'], {key: profile()[key] for key in ('resources', 'network')})
        other = SessionEnvironment.objects.create(session=self.session)
        self.session.current_environment = other
        self.session.save(update_fields=['current_environment'])
        self.session.refresh_from_db()
        self.assertEqual(self.session.current_environment_id, other.pk)

    def test_new_environment_cannot_insert_an_already_bound_profile(self):
        with self.assertRaisesRegex(ValueError, 'binding'):
            SessionEnvironment.objects.create(session=self.session, environment_profile=profile(),
                environment_profile_digest=environment_profile_digest(profile()),
                environment_profile_operation_id='raw-profile', environment_profile_bound_at=timezone.now())

    def test_model_save_cannot_replace_or_clear_bound_profile(self):
        self.load_historical_profile()
        self.environment.refresh_from_db()
        for changed in (profile() | {'workspaceRoot': '/other'}, None):
            self.environment.environment_profile = changed
            with self.subTest(profile=changed), self.assertRaisesRegex(ValueError, 'immutable'):
                self.environment.save(update_fields=['environment_profile'])

    def test_postgres_bulk_and_raw_profile_mutations_are_rejected(self):
        if connection.vendor != 'postgresql':
            self.skipTest('PostgreSQL trigger enforcement requires isolated PostgreSQL')
        self.load_historical_profile()
        for mutation in ('bulk', 'raw'):
            with self.subTest(mutation=mutation), self.assertRaises(IntegrityError), transaction.atomic():
                if mutation == 'bulk':
                    SessionEnvironment.objects.filter(pk=self.environment.pk).update(environment_profile=None)
                else:
                    with connection.cursor() as cursor:
                        cursor.execute('UPDATE app_core_sessionenvironment SET environment_profile=NULL WHERE id=%s', [self.environment.pk])
