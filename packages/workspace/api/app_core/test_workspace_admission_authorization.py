"""Workspace admissions cannot serve as image-bound Runtime grants."""
from copy import deepcopy
from tempfile import TemporaryDirectory

from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile

from django.test import SimpleTestCase, TestCase, override_settings

from .deferred_input import DeferredInputBindingError, resolve_deferred_input, verify_input_run
from .material_files import check_original_budget
from .models import AgentRun, AgentRunAuthorization, RunMaterialScope
from .runtime_contract import (
    WORKSPACE_ADMISSION_SCHEMA, authorization_digest, validate_workspace_admission,
    workspace_admission_proof,
)
from .test_agent_run_authorization import fixture
from .test_hosted_operations import OperationFixture


class WorkspaceAdmissionContractTests(SimpleTestCase):
    def test_distinct_schema_and_strict_environment_policy(self):
        payload = fixture()
        with self.assertRaises(ValueError):
            workspace_admission_proof(payload)
        profile = payload.pop("environmentProfile")
        payload.pop("environmentProfileDigest")
        payload.update(
            schema=WORKSPACE_ADMISSION_SCHEMA, turnId="turn_1", membershipRef="member_1",
            environmentId="env_1", materialScope={"personalLibrary": True, "sharedSourceIds": []},
            environmentPolicy={"network": profile["network"], "resources": profile["resources"]},
        )
        proof = workspace_admission_proof(payload)
        self.assertEqual(proof, workspace_admission_proof(dict(reversed(payload.items()))))
        with self.assertRaises(ValueError):
            authorization_digest(payload)
        for change in (
            {"environmentProfile": profile},
            {"environmentPolicy": {**payload["environmentPolicy"], "imageDigest": profile["imageDigest"]}},
            {"environmentPolicy": {**payload["environmentPolicy"], "network": "unknown"}},
            {"materialScope": {"personalLibrary": 1, "sharedSourceIds": []}},
            {"materialScope": {"personalLibrary": True, "sharedSourceIds": ["x", "x"]}},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                workspace_admission_proof(payload | change)


@override_settings(WORKSPACE_EXECUTOR="worker")
class WorkspaceAdmissionAuthorizationTests(OperationFixture, TestCase):
    def setUp(self):
        super().setUp()
        accepted = self.post()
        self.assertEqual(accepted.status_code, 202, accepted.content)
        self.run = AgentRun.objects.select_related("authorization", "session", "environment").get()
        self.grant = self.run.authorization

    def test_accepts_only_business_policy_and_keeps_input_checks(self):
        self.assertFalse(AgentRun.objects.exclude(allocation_state="neverAllocated").exists())
        self.assertIsNone(self.run.environment.environment_profile)
        self.assertEqual(self.grant.payload["schema"], WORKSPACE_ADMISSION_SCHEMA)
        self.assertEqual(self.grant.payload["environmentPolicy"], {
            "network": self.run.environment.network, "resources": self.run.environment.resource_defaults,
        })
        self.assertNotIn("environmentProfile", self.grant.payload)
        validate_workspace_admission(self.run)
        check_original_budget(self.run)
        self.assertEqual(verify_input_run(self.run, self.grant.digest), self.grant)
        with self.assertRaises(DeferredInputBindingError):
            verify_input_run(self.run, "sha256:" + "0" * 64)
        with self.assertRaises(ValueError):
            authorization_digest(self.grant.payload)

    def test_rejects_stale_run_identity_and_material_scope(self):
        for field in ("modelConfig_id", "turn_id", "membership_ref"):
            original = getattr(self.run, field)
            setattr(self.run, field, "changed")
            with self.subTest(field=field), self.assertRaises(ValueError):
                validate_workspace_admission(self.run)
            setattr(self.run, field, original)
        RunMaterialScope.objects.filter(agent_run=self.run).update(personal_library=False)
        with self.assertRaises(ValueError):
            validate_workspace_admission(self.run)
        RunMaterialScope.objects.filter(agent_run=self.run).delete()
        with self.assertRaises(ValueError):
            validate_workspace_admission(self.run)

    def test_rejects_modified_signature_even_when_relation_was_cached(self):
        AgentRunAuthorization.objects.filter(pk=self.grant.pk).update(signature="invalid")
        with self.assertRaises(ValueError):
            validate_workspace_admission(self.run)

    def test_rejects_another_signed_budget(self):
        changed = deepcopy(self.grant.payload)
        changed["environmentPolicy"]["resources"]["workspaceBytes"] += 1
        digest, signature = workspace_admission_proof(changed)
        AgentRunAuthorization.objects.filter(pk=self.grant.pk).update(
            payload=changed, digest=digest, signature=signature,
        )
        with self.assertRaises(ValueError):
            validate_workspace_admission(self.run)


@override_settings(WORKSPACE_EXECUTOR="worker")
class WorkspaceAdmissionInputTests(OperationFixture, TestCase):
    def test_workspace_can_verify_an_attachment_but_runtime_cannot_access_it(self):
        with TemporaryDirectory() as storage, override_settings(MEDIA_ROOT=storage):
            accepted = self.client.post(self.submit_url, {
                "operationId": "new-upload", "text": "read",
                "modelConfigRef": self.model.pk,
                "files": SimpleUploadedFile("note.txt", b"workspace only", content_type="text/plain"),
            })
            self.assertEqual(accepted.status_code, 202, accepted.content)
            run = AgentRun.objects.get(pk=accepted.json()["agentRunId"])
            grant = run.authorization
            ref, = grant.payload["messageAssetRefs"]
            current = resolve_deferred_input(run, ref, grant.digest)
            self.assertEqual(current["sizeBytes"], len(b"workspace only"))
            identity = {name: current[name] for name in ("inputRef", "sourceVersion", "sha256")}
            projection = {**identity, "virtualPath": current["virtualPath"], "sizeBytes": current["sizeBytes"]}
            for endpoint, schema, fields, error in (
                ("resolve-input", "runtime.deferred_input.resolve.v1", {"inputRef": ref}, "asset_unavailable"),
                ("read-input", "runtime.deferred_input.read.v1", identity, "asset_unavailable"),
                ("validate-inputs", "runtime.projected_input.validate.v1",
                 {"inputs": [projection]}, "projected_input_validation_invalid"),
            ):
                with self.subTest(endpoint=endpoint):
                    response = self.client.post(
                        f"/internal/agent-runs/{endpoint}",
                        {"schema": schema, "agentRunId": run.pk, "authorizationDigest": grant.digest, **fields},
                        content_type="application/json", HTTP_X_INTERNAL_TOKEN=settings.INTERNAL_API_TOKEN,
                    )
                    self.assertEqual(response.status_code, 409)
                    self.assertEqual(response.json(), {"error": error})
