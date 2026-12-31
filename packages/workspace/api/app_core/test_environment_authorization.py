import copy
import json
from pathlib import Path

from django.test import SimpleTestCase, TransactionTestCase

from .test_execution_publication_fencing import ExecutionPublicationFixture


class EnvironmentAuthorizationContractTests(SimpleTestCase):
    def test_signature_matches_shared_vector_and_rejects_unknown_fields(self):
        from .environment_authorization import sign_environment_authorization
        vector = json.loads((Path(__file__).resolve().parents[4] /
            "tests/workspace/fixtures/environment_authorization/v1/valid.json").read_text())
        self.assertEqual(sign_environment_authorization(vector["payload"], "test-key"), vector["signature"])
        for change in ({"executionMode": "persistent"}, {"schema": "unknown"},
                       {"environmentId": ""}, {"instanceId": "caller-selected"}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                sign_environment_authorization(vector["payload"] | change, "test-key")
        with self.assertRaises(ValueError):
            sign_environment_authorization(vector["payload"], "")
        for field in vector["payload"]:
            missing = dict(vector["payload"])
            del missing[field]
            with self.subTest(missing=field), self.assertRaises(ValueError):
                sign_environment_authorization(missing, "test-key")


class EnvironmentAuthorizationAdmissionTests(ExecutionPublicationFixture, TransactionTestCase):
    serialized_rollback = True

    def test_historical_environment_is_bound_without_rewriting_the_original_grant(self):
        from .environment_authorization import build_environment_authorization
        from .environment_lifecycle import acquire_environment_controller, controller_lease_digest
        from .testing import create_session
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        run = self.run
        original = copy.deepcopy((self.authorization.payload, self.authorization.digest, self.authorization.signature))
        authority = acquire_environment_controller(run.pk, self.owner)
        run.refresh_from_db()
        first = build_environment_authorization(run, self.authorization, authority)
        self.assertEqual(first["payload"], {
            "schema": "workspace.environment_authorization.v1",
            "environmentId": run.environment_id, "sessionId": run.session_id,
            "agentRunId": run.pk, "agentRunAuthorizationDigest": self.authorization.digest,
            "executionMode": "perRun", "controllerId": run.pk,
            "controllerEpoch": run.environment.controller_epoch, "controllerPurpose": "execute",
            "controllerLeaseDigest": controller_lease_digest(self.owner),
        })
        with CaptureQueriesContext(connection) as queries:
            run.refresh_from_db()
            self.assertEqual(build_environment_authorization(run, self.authorization, authority), first)
        self.assertTrue(queries)
        self.assertTrue(all(query["sql"].lstrip().upper().startswith("SELECT") for query in queries))
        self.authorization.refresh_from_db()
        self.assertEqual((self.authorization.payload, self.authorization.digest, self.authorization.signature), original)
        foreign = create_session(workspace=self.workspace, owner=self.user)
        run.environment = foreign.current_environment
        with self.assertRaisesMessage(ValueError, "environment_controller_authorization_binding_invalid"):
            build_environment_authorization(run, self.authorization, authority)
