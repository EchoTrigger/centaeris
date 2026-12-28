"""Observable authorization boundaries shared by input and startup consumers."""
from types import SimpleNamespace
from unittest.mock import patch
from django.test import SimpleTestCase, override_settings
from django.utils import timezone
from . import deferred_input as inputs
from .runtime_client import _validate_agent_run_binding
from .runtime_contract import authorization_digest, authorization_signature
from .test_agent_run_authorization import fixture, KEY

@override_settings(AGENT_RUN_AUTHORIZATION_SIGNING_KEY=KEY)
class AuthorizationFlowTests(SimpleTestCase):
    def setUp(self):
        payload = fixture()
        self.run = SimpleNamespace(id=payload["agentRunId"], workspace_id=payload["workspaceId"],
            session_id=payload["sessionId"], user_id=payload["userId"], modelConfig_id=payload["modelConfigRef"],
            thinkingMode=payload["thinkingMode"], session=SimpleNamespace(id=payload["sessionId"], purpose="interactive"),
            environment_id="environment-test", environment=SimpleNamespace(
                id="environment-test", session_id=payload["sessionId"], environment_profile=payload["environmentProfile"],
                environment_profile_digest=payload["environmentProfileDigest"], network="disabled"))
        self.run.authorization = SimpleNamespace(payload=payload, digest=authorization_digest(payload),
            signature=authorization_signature(payload, KEY))
        self.digest = self.run.authorization.digest
        self.membership = self.enterContext(patch.object(inputs, "agent_run_actor_active", return_value=True))
        self.enterContext(patch("app_core.runtime_client.agent_run_membership_is_current", return_value=True))
        self.resource_lookup = self.enterContext(patch("app_core.library_materials.resolve_library_input", return_value=None))

    def resolve(self):
        return inputs.resolved_input_storage(self.run, "undeclared", self.digest)

    def test_valid_authorization_reaches_resource_scope_check(self):
        with patch.object(inputs.SessionAssetLink.objects, "select_related") as links:
            links.return_value.get.side_effect = inputs.SessionAssetLink.DoesNotExist
            with self.assertRaisesRegex(inputs.DeferredInputResolutionError, "asset_unavailable"):
                self.resolve()
        self.resource_lookup.assert_called_once_with(self.run, "undeclared")

    def test_historical_grant_cannot_authorize_a_changed_network_snapshot(self):
        self.run.environment.network = "publicInternet"
        with self.assertRaisesRegex(inputs.DeferredInputBindingError, "binding mismatch"):
            self.resolve()
        self.resource_lookup.assert_not_called()

    def test_membership_failure_precedes_corrupt_payload(self):
        self.membership.return_value = None
        self.run.authorization.payload = {}
        with self.assertRaisesRegex(inputs.DeferredInputBindingError, "Membership"):
            self.resolve()

    def test_digest_failure_precedes_signature_failure(self):
        self.run.authorization.digest = "wrong"
        self.run.authorization.signature = "wrong"
        with self.assertRaisesRegex(inputs.DeferredInputBindingError, "digest mismatch"):
            self.resolve()

    def test_signature_failure_precedes_binding_failure(self):
        self.run.id = "other_run"
        self.run.authorization.signature = "wrong"
        with self.assertRaisesRegex(inputs.DeferredInputBindingError, "signature mismatch"):
            self.resolve()

    def test_each_run_identity_is_bound(self):
        for field in ("id", "workspace_id", "session_id", "user_id", "modelConfig_id"):
            with self.subTest(field=field):
                original = getattr(self.run, field)
                setattr(self.run, field, "other")
                with self.assertRaisesRegex(inputs.DeferredInputBindingError, "binding mismatch"):
                    self.resolve()
                setattr(self.run, field, original)

    def test_startup_also_binds_thinking_mode(self):
        self.assertIs(_validate_agent_run_binding(self.run), self.run.authorization)
        self.run.thinkingMode = None
        with self.assertRaisesRegex(RuntimeError, "binding mismatch"):
            _validate_agent_run_binding(self.run)
        # Input authority does not depend on the current reasoning selection.
        self.test_valid_authorization_reaches_resource_scope_check()

    def test_agent_run_api_start_and_cleanup_force_per_run_environment(self):
        from .runtime_client import build_agent_run_start, build_agent_run_cleanup
        self.run.pk = self.run.id
        self.run.session.purpose = "agentRunApi"
        self.run.membership_ref = "membership-test"
        self.run.createdAt = timezone.now()
        self.run.turn_id = "turn-test"
        self.run.prompt = "Generate a document"
        self.run.agent_instructions = ""
        self.run.tailPolicy = "append"
        self.run.modelConfig = SimpleNamespace(contextTokens=8192, maxOutputTokens=4096)
        payload = self.run.authorization.payload
        payload["schema"] = "workspace.agent_run_authorization.v3"
        payload["executionPolicy"] = {"purpose": "agentRunApi", "deadlineAtMs": 1_800_000_000_000}
        self.run.authorization.digest = authorization_digest(payload)
        self.run.authorization.signature = authorization_signature(payload, KEY)
        authority = {"environmentId": self.run.environment_id, "controllerId": self.run.id,
            "controllerEpoch": 1, "controllerLeaseDigest": "sha256:" + "a" * 64,
            "controllerPurpose": "execute"}
        with patch("app_core.shared_source_scope.shared_source_ids_for_run", return_value=()), \
                patch("app_core.model_access.run_model_allowed", return_value=True):
            start = build_agent_run_start(self.run, controller_authority=authority, execution_mode="retained")
        self.assertEqual(start["environmentAuthorization"]["payload"]["executionMode"], "perRun")
        self.assertNotIn("sharedMaterialContext", start)
        authority["controllerPurpose"] = "cleanup"
        cleanup = build_agent_run_cleanup(self.run, authority, execution_mode="retained")
        self.assertEqual(cleanup["environmentAuthorization"]["payload"]["executionMode"], "perRun")

    def test_revocation_blocks_execution_but_retains_immutable_cancel_control(self):
        from .runtime_client import build_agent_run_control
        self.run.pk = self.run.id
        with patch("app_core.runtime_client.agent_run_membership_is_current", return_value=False):
            with self.assertRaisesRegex(RuntimeError, "no longer current"):
                build_agent_run_control(self.run)
            control = build_agent_run_control(self.run, require_current_authority=False)
        self.assertEqual(control["authorizationDigest"], self.run.authorization.digest)
        self.assertEqual(control["authorizationSignature"], self.run.authorization.signature)

    def test_environment_must_belong_to_the_signed_session_before_startup_or_input_access(self):
        for attribute, value in (("environment_id", None), ("environment_id", "different-environment")):
            with self.subTest(attribute=attribute, value=value):
                original = getattr(self.run, attribute)
                setattr(self.run, attribute, value)
                with self.assertRaisesRegex(RuntimeError, "binding mismatch"):
                    _validate_agent_run_binding(self.run)
                with self.assertRaisesRegex(inputs.DeferredInputBindingError, "binding mismatch"):
                    self.resolve()
                setattr(self.run, attribute, original)
        self.run.environment.session_id = "another-session"
        with self.assertRaisesRegex(RuntimeError, "binding mismatch"):
            _validate_agent_run_binding(self.run)
        with self.assertRaisesRegex(inputs.DeferredInputBindingError, "binding mismatch"):
            self.resolve()

    def prepare_storage(self):
        declared = self.run.authorization.payload["assetRefs"][0]
        identity = declared["inputIdentity"]
        self.resolved = {"displayName": declared["displayName"], "contentType": declared["contentType"],
            "ownerKind": identity["ownerKind"], "objectRef": identity["ownerId"],
            "sourceVersion": str(identity["generation"]), "sha256": identity["sha256"],
            "sizeBytes": declared["sizeBytes"]}
        link = SimpleNamespace(sourceObject=SimpleNamespace(storageKey="private/test"), userLibraryObject=None, artifact=None)
        query = self.enterContext(patch.object(inputs.SessionAssetLink.objects, "select_related"))
        query.return_value.get.return_value = link
        self.resource = self.enterContext(patch.object(inputs, "resolved_input_for_link", return_value=self.resolved))
        self.enterContext(patch.object(inputs, "allocated_virtual_paths", return_value={"input_1": "/mnt/inputs/test"}))
        self.blob_exists = self.enterContext(patch("app_core.note_content.default_storage.exists", return_value=True))
        return inputs.input_storage_batch(self.run, self.digest)

    def test_batch_rechecks_membership_and_current_resource(self):
        read = self.prepare_storage()
        self.assertEqual(read("input_1")[1].storage_key, "private/test")
        self.resolved["sourceVersion"] = "2"
        with self.assertRaisesRegex(inputs.DeferredInputBindingError, "identity changed"):
            read("input_1")
        self.membership.return_value = None
        with self.assertRaisesRegex(inputs.DeferredInputBindingError, "Membership"):
            read("input_1")

    def test_batch_revalidates_changed_authorization_and_identity(self):
        read = self.prepare_storage()
        read("input_1")
        self.run.id = "other"
        with self.assertRaisesRegex(inputs.DeferredInputBindingError, "binding mismatch"):
            read("input_1")
        self.run.id = self.run.authorization.payload["agentRunId"]
        self.run.authorization.signature = "bad"
        with self.assertRaisesRegex(inputs.DeferredInputBindingError, "signature mismatch"):
            read("input_1")

    def test_batch_computes_one_digest_but_never_caches_resource_authority(self):
        read = self.prepare_storage()
        with patch.object(inputs, "authorization_digest", wraps=authorization_digest) as digest:
            read("input_1")
            read("input_1")
            self.assertEqual(digest.call_count, 1)
        self.assertEqual(self.membership.call_count, 2)
        self.assertEqual(self.resource.call_count, 2)
        # A fresh request must verify authorization again.
        with patch.object(inputs, "authorization_digest", wraps=authorization_digest) as digest:
            inputs.input_storage_batch(self.run, self.digest)("input_1")
            self.assertEqual(digest.call_count, 1)

    def test_batch_detects_in_place_payload_tampering(self):
        read = self.prepare_storage()
        read("input_1")
        self.run.authorization.payload["userId"] = "other_user"
        with self.assertRaisesRegex(inputs.DeferredInputBindingError, "digest mismatch"):
            read("input_1")

    def test_batch_does_not_cache_blob_availability(self):
        read = self.prepare_storage()
        read("input_1")
        self.blob_exists.return_value = False
        with self.assertRaisesRegex(inputs.DeferredInputResolutionError, "asset_unavailable"):
            read("input_1")
