"""Workspace HTTP admission and use of immutable per-Run attachment grants."""

from io import BytesIO
import json
from unittest.mock import patch

from asgiref.sync import async_to_sync
from django.conf import settings
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import Client, TestCase
from PIL import Image

from api.ninja_api import api
from . import test_shared_material_retrieval as shared
from .assets import DeferredInputResolutionError, store_bytes
from .deferred_input import resolve_deferred_input
from .material_contract import KnowledgeError
from .material_identity import representation_id
from .models import AgentRun, DerivedRepresentation, SessionAssetLink, WorkspaceMembership
from .presentation_activity import pending_agent_run_supplements
from .runtime_schema_test_helpers import isolate_runtime_schema
from .test_hosted_operations import OperationFixture
from .testing import create_session


def image():
    output = BytesIO()
    Image.new("RGB", (2, 2), "blue").save(output, "PNG")
    return SimpleUploadedFile("image.png", output.getvalue(), content_type="image/png")


def document():
    return SimpleUploadedFile("memo.txt", b"the lighthouse", content_type="text/plain")


class AttachmentOnlyMessages(OperationFixture, TestCase):
    def test_attachment_only_message_rejects_more_than_fifty_session_links(self):
        sid = self.create().json()["sessionId"]
        refs = []
        for batch in (range(50), range(50, 51)):
            files = [SimpleUploadedFile(f"{i}.txt", str(i).encode()) for i in batch]
            uploads = self.client.post(f"/api/sessions/{sid}/uploads", {"files": files})
            self.assertEqual(uploads.status_code, 201, uploads.content)
            refs.extend(link["id"] for link in uploads.json()["assets"])
        url = f"{self.create_url}/{sid}/messages"
        result = self.post(url, text="", attachmentRefs=sorted(refs))
        self.assertEqual(result.status_code, 400, result.content)
        self.assertEqual(result.json(), {"error": "invalid_attachment_refs"})
        self.assertFalse(AgentRun.objects.exists())
        accepted = self.post(url, text="", attachmentRefs=sorted(refs[:50]))
        self.assertEqual(accepted.status_code, 202, accepted.content)

    def test_attachment_only_upload_rejects_unsupported_and_malformed_images(self):
        for name, data, mime in (("bad.gif", b"GIF89a", "image/gif"),
                                 ("bad.svg", b"<svg/>", "image/svg+xml"),
                                 ("bad.png", b"not an image", "image/png")):
            with self.subTest(name=name):
                response = self.client.post(self.submit_url, {
                    "operationId": "invalid-image", "modelConfigRef": self.model.pk,
                    "files": SimpleUploadedFile(name, data, content_type=mime),
                })
                self.assertEqual(response.status_code, 400, response.content)
                self.assertEqual(response.json(), {"error": "invalid_attachment_refs"})
                self.assertFalse(AgentRun.objects.exists())
                self.assertFalse(SessionAssetLink.objects.exists())

    def test_existing_image_only_message_checks_size_before_acceptance(self):
        sid = self.create().json()["sessionId"]
        link = self.client.post(f"/api/sessions/{sid}/uploads", {"files": image()}).json()["assets"][0]
        with patch("app_core.model_adapter.images.MODEL_INPUT_IMAGE_MAX_BYTES", 1):
            response = self.post(f"{self.create_url}/{sid}/messages", text="", attachmentRefs=[link["id"]])
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json(), {"error": "invalid_attachment_refs"})
        self.assertFalse(AgentRun.objects.exists())

    def test_session_asset_alias_is_declared_in_the_browser_contract(self):
        schema = api.get_openapi_schema()["components"]["schemas"]["SessionAssetResponse"]
        self.assertIn("materialInputRef", schema["required"])
        self.assertEqual({item["type"] for item in schema["properties"]["materialInputRef"]["anyOf"]},
                         {"string", "null"})

    def test_new_session_image_only_replays_the_receipt(self):
        def send():
            return self.client.post(self.submit_url, {
                "operationId": "upload-image", "modelConfigRef": self.model.pk, "files": image(),
            })

        first = send()
        self.assertEqual(first.status_code, 202, first.content)
        self.assertEqual(send().json(), first.json())
        self.assertEqual(self.query(operation_id="upload-image").json(), first.json())
        run = AgentRun.objects.get()
        self.assertEqual(run.prompt, "")
        self.assertTrue(run.session.title)
        self.assertEqual(run.authorization.payload["messageAssetRefs"], [SessionAssetLink.objects.get().pk])

    def test_existing_session_document_only_and_empty_rejection(self):
        session_id = self.create().json()["sessionId"]
        link = self.client.post(f"/api/sessions/{session_id}/uploads", {"files": document()}).json()["assets"][0]
        url = f"{self.create_url}/{session_id}/messages"
        self.assertEqual(self.post(url, text="  ").status_code, 400)
        first = self.post(url, text="", attachmentRefs=[link["id"]])
        self.assertEqual(first.status_code, 202, first.content)
        self.assertEqual(self.post(url, text="", attachmentRefs=[link["id"]]).json(), first.json())
        run = AgentRun.objects.get()
        self.assertEqual(run.prompt, "")
        self.assertEqual(run.authorization.payload["messageAssetRefs"], [link["id"]])


class SupplementAttachmentTests(TestCase):
    def setUp(self):
        isolate_runtime_schema(self)
        with connection.cursor() as cursor:
            cursor.execute("CREATE SCHEMA runtime")
            cursor.execute("CREATE TABLE runtime.runtime_turn_supplement_queues("
                           "agent_run_id text PRIMARY KEY, session_id text, authorization_digest text, entries_json text)")
            cursor.execute("CREATE TABLE runtime.runtime_turn_supplement_inputs("
                           "agent_run_id text, input_ref text, declared_json text, PRIMARY KEY(agent_run_id, input_ref))")
        f = self.f = shared.SharedMaterialRetrievalTests()
        f.setUp()
        self.run = f.run = f.shared_run(personal=False)
        self.run.status = "running"
        self.run.save(update_fields=["status"])
        self.client.force_login(f.user)
        self.url = f"/api/sessions/{f.session.pk}/agent-runs/{self.run.pk}/supplements"
        self.refs = self.upload(f.session, [image(), document()])
        self.runtime = self.enterContext(patch("app_core.runtime_client.request_json", return_value={
            "schema": "runtime.agent_run.supplement.result.v1", "agentRunId": self.run.pk,
            "sessionId": f.session.pk, "supplementId": "extra", "accepted": True,
            "disposition": "accepted", "queuedCount": 1, "queueRevision": 1,
        }))

    def upload(self, session, files):
        result = self.client.post(f"/api/sessions/{session.pk}/uploads", {"files": files})
        self.assertEqual(result.status_code, 201, result.content)
        return [item["id"] for item in result.json()["assets"]]

    def post(self, client=None, **fields):
        return (client or self.client).post(self.url, json.dumps({"supplementId": "extra", **fields}),
                                            content_type="application/json")

    def admit(self, **fields):
        accepted = self.post(attachmentRefs=self.refs, **fields)
        self.assertEqual(accepted.status_code, 202, accepted.content)
        path, body = self.runtime.call_args.args
        self.assertEqual(path, "/internal/agent-runs/supplement")
        self.assertEqual(body["agentRunControl"]["authorization"], self.run.authorization.payload)
        self.assertEqual(body["agentRunControl"]["authorization"]["assetRefs"], [])
        self.assertEqual([item["inputRef"] for item in body["attachments"]], self.refs)
        self.assertEqual(body["message"], fields.get("message", ""))
        entry = {"sequence": 1, "supplementId": "extra", "message": body["message"],
                 "createdAtMs": 42, "claimToken": None, "claimLeaseOwner": None, "attachments": [
                     {key: item[key] for key in ("inputRef", "displayName", "contentType")}
                     for item in body["attachments"]]}
        with connection.cursor() as cursor:
            cursor.execute("INSERT INTO runtime.runtime_turn_supplement_queues VALUES (%s,%s,%s,%s)",
                           [self.run.pk, self.f.session.pk, self.run.authorization.digest, json.dumps([entry])])
            for item in body["attachments"]:
                cursor.execute("INSERT INTO runtime.runtime_turn_supplement_inputs VALUES (%s,%s,%s)",
                               [self.run.pk, item["inputRef"], json.dumps(item)])
        return body["attachments"]

    def read(self, item):
        return self.client.post("/internal/agent-runs/read-input", data=json.dumps({
            "schema": "runtime.deferred_input.read.v1", "agentRunId": self.run.pk,
            "authorizationDigest": self.run.authorization.digest, "inputRef": item["inputRef"],
            "sourceVersion": str(item["inputIdentity"]["generation"]), "sha256": item["inputIdentity"]["sha256"],
        }), content_type="application/json", HTTP_X_INTERNAL_TOKEN=settings.INTERNAL_API_TOKEN)

    def test_late_uploads_bind_only_after_acceptance_and_survive_ack(self):
        another = self.upload(self.f.session, [SimpleUploadedFile("excluded.txt", b"excluded")])[0]
        with self.assertRaises(DeferredInputResolutionError):
            resolve_deferred_input(self.run, self.refs[0], self.run.authorization.digest)
        photo, memo = self.admit(message="Read these together")
        with connection.cursor() as cursor:
            cursor.execute("UPDATE runtime.runtime_turn_supplement_queues SET entries_json='[]'")
        self.assertEqual(pending_agent_run_supplements(self.run), [])
        with self.assertRaises(DeferredInputResolutionError):
            resolve_deferred_input(self.run, another, self.run.authorization.digest)
        for item, expected in ((photo, image().read()), (memo, document().read())):
            response = self.read(item)
            self.assertEqual(response.status_code, 200)

            async def consume():
                return b"".join([chunk async for chunk in response.streaming_content])

            self.assertEqual(async_to_sync(consume)(), expected)
        self.run.authorization.refresh_from_db()
        self.assertEqual(self.run.authorization.payload["assetRefs"], [])

    def test_read_material_accesses_the_uploaded_document_without_library_scope(self):
        _, memo = self.admit()
        self.assertEqual(pending_agent_run_supplements(self.run), [
            {"supplementId": "extra", "message": "", "attachmentRefs": self.refs},
        ])
        identity = memo["inputIdentity"]
        stored = store_bytes(document().read(), "canonical", "memo.md", "text/markdown")
        DerivedRepresentation.objects.create(
            representationId=representation_id(identity, self.f.spec.pk), ownerKind=identity["ownerKind"],
            ownerId=identity["ownerId"], ownerContentGeneration=identity["generation"], ownerSha256=identity["sha256"],
            processingSpecification=self.f.spec, pageCount=1, canonicalTextKey=stored["storageKey"],
            canonicalTextSizeBytes=stored["sizeBytes"], canonicalTextSha256=stored["sha256"], manifest={"pages": []},
        )
        result, _ = self.f.tool("read_material", {"input_ref": self.refs[1]}, save=True)
        self.assertEqual(result["items"][0]["content"], "the lighthouse")
        search, _ = self.f.tool("search_materials", {"input_refs": [self.refs[1]], "query": "lighthouse"})
        self.assertEqual(search["effectiveScope"], {"selection": "explicit", "sources": ["attached"]})
        excluded = self.f.attach(self.f.note).pk
        with self.assertRaises(KnowledgeError):
            self.f.tool("search_materials", {"input_refs": [excluded], "query": "lighthouse"})
        with self.assertRaises(KnowledgeError):
            self.f.tool("read_material", {"input_ref": excluded})

    def test_changed_body_and_revoked_ownership_reject_reads(self):
        _, memo = self.admit()
        owner = SessionAssetLink.objects.get(pk=memo["inputRef"]).userLibraryObject
        with default_storage.open(owner.storageKey, "wb") as stream:
            stream.write(b"X" * owner.sizeBytes)
        self.assertEqual(self.read(memo).status_code, 409)
        self.assertEqual(self.post(message="not alone", attachmentRefs=self.refs).status_code, 400)
        self.runtime.assert_called_once()
        WorkspaceMembership.objects.filter(workspace=self.f.workspace, user=self.f.user).delete()
        self.assertEqual(self.post(message="denied", attachmentRefs=self.refs).status_code, 404)
        self.assertNotEqual(self.read(memo).status_code, 200)

    def test_initial_input_identity_is_reserved(self):
        response = self.post(supplementId=self.run.pk, attachmentRefs=self.refs)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json(), {"error": "turn_supplement_id_invalid"})
        self.runtime.assert_not_called()

    def test_no_partial_submission_or_csrf_bypass(self):
        other = create_session(workspace=self.f.workspace, owner=self.f.user)
        foreign = self.upload(other, [document()])[0]
        for refs in ([self.refs[0], foreign], [self.refs[1], "bad"], self.refs * 2, [" "], ["bad\0ref"]):
            with self.subTest(refs=refs):
                self.assertEqual(self.post(message="never alone", attachmentRefs=refs).status_code, 400)
        self.assertEqual(self.post(message=" ").status_code, 400)
        self.assertEqual(self.post(files=["raw"]).status_code, 400)
        strict = Client(enforce_csrf_checks=True)
        strict.force_login(self.f.user)
        self.assertEqual(self.post(strict, attachmentRefs=self.refs).status_code, 403)
        self.client.force_login(self.f.other)
        self.assertEqual(self.post(attachmentRefs=self.refs).status_code, 404)
        self.runtime.assert_not_called()

    def test_source_revocation_stops_both_read_and_resubmission(self):
        link = self.f.attach_source(self.f.file("source.txt", "confidential"))
        self.refs.append(link.pk)
        source = self.admit()[-1]
        self.f.grant.delete()
        self.assertEqual(self.read(source).status_code, 409)
        self.assertEqual(self.post(message="not alone", attachmentRefs=self.refs).status_code, 400)
        self.runtime.assert_called_once()

    def test_admission_is_bound_to_the_authorized_run_and_exact_generation(self):
        _, memo = self.admit()
        with connection.cursor() as cursor:
            cursor.execute("UPDATE runtime.runtime_turn_supplement_queues SET authorization_digest='different'")
        self.assertEqual(self.read(memo).status_code, 409)
        memo["inputIdentity"]["generation"] += 1
        with connection.cursor() as cursor:
            cursor.execute("UPDATE runtime.runtime_turn_supplement_queues SET authorization_digest=%s",
                           [self.run.authorization.digest])
            cursor.execute("UPDATE runtime.runtime_turn_supplement_inputs SET declared_json=%s WHERE input_ref=%s",
                           [json.dumps(memo), memo["inputRef"]])
        self.assertNotEqual(self.read(memo).status_code, 200)

    def test_openapi_documents_async_receipt_and_failure_responses(self):
        schema = api.get_openapi_schema()
        post = schema["paths"]["/api/sessions/{session_id}/agent-runs/{agent_run_id}/supplements"]["post"]
        body = schema["components"]["schemas"]["AgentRunSupplementRequest"]
        self.assertEqual(body["required"], ["supplementId"])
        self.assertTrue(body["properties"]["attachmentRefs"]["uniqueItems"])
        self.assertTrue({"202", "400", "403", "404", "409", "503"}.issubset(map(str, post["responses"])))
