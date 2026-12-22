"""Use persisted child calls and PostgreSQL leases through the actual API boundaries."""
import hashlib
import json
from unittest.mock import patch

from asgiref.sync import async_to_sync
from django.conf import settings
from django.core.files.storage import default_storage
from django.db import connection
from django.test import TransactionTestCase

from .artifact_storage_test_fixtures import install_artifact_client
from .library_materials import library_descriptor
from .material_identity import processing_spec_digest
from .models import AgentRun, ArtifactPublication, RunMaterialAdmission, SessionEvent, SubagentMaterialCall
from .test_personal_library_materials import PersonalLibraryMaterialFixture
from .test_platform_mcp import call_material_tool, processing_specification
from .testing import leased_model_execution_fixture, leased_subagent_job_fixture


class DelegatedToolsTests(PersonalLibraryMaterialFixture, TransactionTestCase):
    serialized_rollback = True

    def setUp(self):
        super().setUp()
        self.record = self.new_run()
        leased_model_execution_fixture(self, self.record)
        self.identity = {"agentRunId": self.record.pk, "authorizationDigest": self.record.authorization.digest}
        self.child = leased_subagent_job_fixture(self.record)
        with connection.cursor() as cursor:
            cursor.execute("""ALTER TABLE runtime.runtime_events ADD COLUMN session_id text,
                ADD COLUMN task_id text, ADD COLUMN visibility text, ADD COLUMN payload_json text""")
        self.store = install_artifact_client(self)

    def finish_parent(self, kind="agent_run_completed"):
        run = self.record
        SessionEvent.objects.create(eventId=kind, workspace=self.workspace, session=self.session, agent_run=run,
            sequence=11, agent_run_sequence=11, projects_to_agent_run_stream=False,
            createdAtMs=1, payload={"type": kind})
        AgentRun.objects.filter(pk=run.pk).update(status="completed")

    def commit_call(self, child, name, arguments):
        job = child["subagentJobId"]
        provider = "centaeris.artifact" if name == "publish_artifact" else "workspace.materials"
        digest = "sha256:" + "f" * 64
        contract = {"name": name, "providerId": provider, "contractDigest": digest}
        event = {"schema": "subagent_tool_call_commit.v1", "agentRunId": job, "providerId": provider,
            "toolContractDigest": digest, "call": {"id": "same", "name": name, "args_json": json.dumps(arguments)}}
        with connection.cursor() as cursor:
            cursor.execute("SELECT content FROM runtime.external_context_objects WHERE object_id=%s", [job])
            packet = json.loads(cursor.fetchone()[0])
            packet["workPacket"].update(allowedTools=[name], delegatedToolContracts=[contract])
            cursor.execute("UPDATE runtime.external_context_objects SET content=%s WHERE object_id=%s",
                           [json.dumps(packet), job])
            cursor.execute("""INSERT INTO runtime.runtime_events
                SELECT %s, 'subagent_tool_call_committed', child_session_id, 'same', 'internal', %s
                FROM runtime.subagent_job_bindings WHERE job_id=%s""",
                [f"subagent_tool_call_commit:{job}:same", json.dumps(event), job])

    def send(self, path, body):
        return self.client.post("/internal/" + path, data=json.dumps(body), content_type="application/json",
                                HTTP_X_INTERNAL_TOKEN=settings.INTERNAL_API_TOKEN)

    def publish(self, child, filename):
        data = filename.encode()
        identity = [self.record.pk, child["subagentJobId"], "same"]
        publication = "pub_" + hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()
        body = self.identity | child | {"toolCallId": "same", "publicationId": publication}
        metadata = json.dumps(dict(body, schema="artifact.publication.v1", filename=filename, sizeBytes=len(data),
                                   sha256="sha256:" + hashlib.sha256(data).hexdigest())).encode()
        response = self.client.post("/internal/artifacts/publish", len(metadata).to_bytes(4, "big") + metadata + data,
            content_type="application/octet-stream", HTTP_X_INTERNAL_TOKEN=settings.INTERNAL_API_TOKEN)
        return response, dict(body, schema="artifact.publication.status.v1")

    def revoke(self):
        with connection.cursor() as cursor:
            cursor.execute("UPDATE runtime.runtime_jobs SET lease_owner='replacement-child-lease' WHERE job_kind='subagent.run'")

    def test_child_publications_are_distinct_and_replay_under_current_lease(self):
        self.finish_parent()
        sibling = leased_subagent_job_fixture(self.record, "subagent.run:second", "other")
        for child, name in ((self.child, "one.txt"), (sibling, "two.txt")):
            self.commit_call(child, "publish_artifact", {"path": "/mnt/data/" + name})
            response, status = self.publish(child, name)
            self.assertEqual(response.status_code, 201, response.content)
            self.assertEqual(self.send("artifacts/status", status).status_code, 200)
        self.revoke()
        self.assertEqual(self.send("artifacts/status", status).status_code, 403)
        response, _ = self.publish(dict(sibling, subagentLeaseOwner="replacement-child-lease"), "two.txt")
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(len(self.store.objects), 2)
        self.assertEqual(ArtifactPublication.objects.count(), 2)

    def test_revocation_during_storage_write_fences_publication(self):
        self.finish_parent()
        self.commit_call(self.child, "publish_artifact", {"path": "/mnt/data/result.txt"})
        put = self.store.put_object

        def revoke(**kwargs):
            self.revoke()
            return put(**kwargs)

        with patch.object(self.store, "put_object", side_effect=revoke):
            response, _ = self.publish(self.child, "result.txt")
        self.assertEqual(response.status_code, 403, response.content)
        self.assertEqual(ArtifactPublication.objects.get().status, "staging")

    def test_revocation_during_library_save_discards_only_the_new_copy(self):
        from .models import UserLibraryLink, UserLibraryObject

        self.finish_parent()
        self.commit_call(self.child, "publish_artifact", {"path": "/mnt/data/result.txt"})
        save = default_storage.save
        copies = []

        def revoke_after_save(*args, **kwargs):
            key = save(*args, **kwargs)
            copies.append(key)
            self.revoke()
            return key

        with patch.object(default_storage, "save", side_effect=revoke_after_save):
            response, _ = self.publish(self.child, "result.txt")
        self.assertEqual(response.status_code, 403, response.content)
        publication = ArtifactPublication.objects.get()
        self.assertEqual((publication.status, publication.artifact.status), ("staging", "staging"))
        self.assertEqual(len(copies), 1)
        self.assertFalse(default_storage.exists(copies[0]))
        self.assertFalse(UserLibraryObject.objects.filter(storageKey=copies[0]).exists())
        self.assertFalse(UserLibraryLink.objects.filter(sourceRefId=publication.artifact_id).exists())
        self.assertTrue(UserLibraryObject.objects.filter(pk=self.note.pk).exists())

    def test_artifact_requires_bound_tool_and_normal_completion(self):
        self.assertEqual(self.publish(self.child, "result.txt")[0].status_code, 403)
        self.commit_call(self.child, "publish_artifact", {"path": "/mnt/data/result.txt"})
        self.assertEqual(self.publish(self.child, "other.txt")[0].status_code, 403)
        self.finish_parent("agent_run_failed")
        self.assertEqual(self.publish(self.child, "result.txt")[0].status_code, 403)
        self.assertFalse(ArtifactPublication.objects.exists())

    def test_original_delivery_is_bound_through_confirm_and_rejects_revoked_lease(self):
        ref = library_descriptor(self.record, self.note)["inputRef"]
        self.commit_call(self.child, "read_material", {"input_ref": ref, "delivery": "execution_file"})
        self.finish_parent()
        body = self.identity | self.child | {"callId": "same", "inputRef": ref}
        prepared = self.internal("prepare", dict(body, schema="workspace.material.prepare.v1"))
        self.assertEqual(prepared.status_code, 200, prepared.content)
        original = prepared.json()["resolvedInput"]
        body.update(sourceVersion=original["sourceVersion"], sha256=original["sha256"])
        read = dict(body, schema="runtime.deferred_input.read.v1")
        self.assertEqual(self.send("agent-runs/read-input", dict(read, callId="wrong")).status_code, 400)
        response = self.send("agent-runs/read-input", read)
        self.assertEqual(response.status_code, 200)
        response.close()
        confirm = dict(body, schema="workspace.material.confirm.v1")
        self.revoke()
        self.assertEqual(self.internal("confirm", confirm).status_code, 403)
        self.assertFalse(RunMaterialAdmission.objects.get().confirmed)
        confirmed = self.internal("confirm", dict(confirm, subagentLeaseOwner="replacement-child-lease"))
        self.assertEqual(confirmed.status_code, 200, confirmed.content)
        admission = RunMaterialAdmission.objects.get()
        self.assertTrue(admission.confirmed)
        self.assertIsNone(admission.origin_call_id)
        self.assertEqual(admission.child_call.job_id, self.child["subagentJobId"])

    def test_child_evidence_replays_without_polluting_parent_citations(self):
        from .delegated_execution import parse_child
        from .material_delivery import save_search_response
        from .material_receipts import authorize_call, citation_projections, persist_receipt
        from .models import MaterialEvidenceReceipt, MaterialResultSnapshot

        self.finish_parent()
        arguments = {"query": "report"}
        self.commit_call(self.child, "search_materials", arguments)
        access = self.access(self.record)
        access.child = parse_child(self.child)
        call = authorize_call(access, "same", "search_materials", arguments)
        item = {"inputRef": "input", "ownerRef": "source", "ownerKind": "sourceObject",
                "displayName": "Report", "evidenceKind": "workspaceSource",
                "ownerSha256": "sha256:" + "b" * 64, "ownerGeneration": 1,
                "representationId": "representation:sha256:" + "c" * 64, "specDigest": access.spec_digest,
                "evidenceSha256": "sha256:" + "e" * 64, "locator": {"kind": "textSpan"},
                "citationAllowed": True, "content": "evidence"}
        result = save_search_response(access, call, {"hits": [item], "_scope": {"bindings": []}})
        receipt = persist_receipt(access, call, "search_materials", result)
        self.assertEqual(persist_receipt(access, call, "search_materials", result), receipt)
        self.assertEqual(MaterialEvidenceReceipt.objects.get().child_call_id, call.pk)
        self.assertEqual(MaterialResultSnapshot.objects.get().child_call_id, call.pk)
        self.assertEqual(citation_projections(self.record), [])

    def test_material_metadata_and_operations_recheck_lease_before_delivery(self):
        self.finish_parent()
        spec = processing_specification()
        data = dict(self.identity, schema="workspace.mcp.credential.issue.v1", processingSpecification=spec,
                    specDigest=processing_spec_digest(spec))

        def revoke_and_return(*args, **kwargs):
            self.revoke()
            return {"value": "undeliverable-result"}

        for name in ("list_materials", "get_operation", "cancel_operation"):
            with self.subTest(name=name):
                child = leased_subagent_job_fixture(self.record, "subagent.run:" + name, name)
                arguments = {"scope": "library"} if name == "list_materials" else {"operation_id": "task"}
                self.commit_call(child, name, arguments)
                token = self.send("mcp/credential", data | child).json()["accessToken"]
                target = ("app_core.material_discovery.list_materials" if name == "list_materials"
                          else "app_core.platform_mcp.operation_result")
                with patch(target, side_effect=revoke_and_return) as dispatch:
                    response = async_to_sync(call_material_tool)(token, name, arguments, call_id="same")
                dispatch.assert_called_once()
                self.assertTrue(response.json()["result"]["isError"])
                self.assertNotIn(b"undeliverable-result", response.content)

    def test_material_credential_requires_current_child_and_matching_runtime_call(self):
        self.commit_call(self.child, "list_materials", {"scope": "library"})
        spec = processing_specification()
        data = dict(self.identity, schema="workspace.mcp.credential.issue.v1", processingSpecification=spec,
                    specDigest=processing_spec_digest(spec))
        self.assertEqual(self.send("mcp/credential", dict(data, subagentJobId="forged")).status_code, 400)
        credential = self.send("mcp/credential", data | self.child)
        self.assertEqual(credential.status_code, 200, credential.content)
        token = credential.json()["accessToken"]
        self.finish_parent()

        def request(scope, call_id="same"):
            return async_to_sync(call_material_tool)(token, "list_materials", {"scope": scope}, call_id=call_id)

        self.assertTrue(request("all").json()["result"]["isError"])
        self.assertTrue(request("library", None).json()["result"]["isError"])
        self.assertFalse(request("library").json()["result"]["isError"])
        self.assertEqual(SubagentMaterialCall.objects.get().job_id, self.child["subagentJobId"])
        self.assertFalse(SessionEvent.objects.filter(payload__type="tool_call").exists())
        self.revoke()
        self.assertEqual(request("library").status_code, 401)
