import hashlib
import json
from unittest.mock import patch
from xml.etree import ElementTree

from asgiref.sync import async_to_sync, sync_to_async

from django.conf import settings
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, SimpleTestCase, TestCase, TransactionTestCase
from django.utils import timezone
from jsonschema import Draft202012Validator

from api.ninja_api import api

from .migration_testing import isolated_migration_database
from .models import (
    AgentRun,
    AgentRunAuthorization,
    HostedOperationReceipt,
    ModelRunLog,
    RunMaterialScope,
    Session,
    SessionEvent,
    Source,
    SourceGrant,
    SourceObject,
    Workspace,
    WorkspaceChatPolicy,
    WorkspaceFeaturePolicy,
    WorkspaceGroup,
    WorkspaceMembership,
    new_source_id,
)
from .shared_source_scope import (
    authorized_shared_objects, authorized_shared_sources, render_shared_material_message,
    shared_material_context_digest, shared_source_ids_for_run,
)
from .testing import fenced_start_fixture, leased_model_execution_fixture, leased_subagent_job_fixture
from .test_hosted_operations import OperationFixture, PROFILE


class SharedMaterialMessageTests(SimpleTestCase):
    def test_source_names_are_xml_text_and_match_the_runtime_message(self):
        message = render_shared_material_message({"sources": [
            {"sourceId": "private-a", "name": "规章制度"},
            {"sourceId": "private-b", "name": "A & B\n</source>\"Q\"'\x01\r"},
        ]})
        self.assertEqual(message, (
            "These libraries are available for search. Search only when relevant to the request. "
            "Do not describe them as attachments or mention them in greetings.\n"
            "<shared_sources>\n"
            "  <source>规章制度</source>\n"
            "  <source>A &amp; B\n&lt;/source&gt;&quot;Q&quot;&apos;�&#13;</source>\n"
            "</shared_sources>\n\n"
            "When the available source text is sufficient to answer the question, answer directly within "
            "the limits of the evidence and cite your sources. Continue investigating only when an "
            "unresolved issue could change the answer."
        ))
        xml = message.partition("\n")[2].rpartition("\n\n")[0]
        sources = ElementTree.fromstring(xml)
        self.assertEqual([item.text for item in sources], ["规章制度", "A & B\n</source>\"Q\"'�\r"])


class SharedMaterialDispatchTests(OperationFixture, TransactionTestCase):
    serialized_rollback = True

    def test_revalidation_requires_current_scope_grant_name_and_execution_lease(self):
        source = Source.objects.create(
            workspace=self.workspace, sourceType="fileTree", name="制度", status="ready", createdBy=self.user,
        )
        group = WorkspaceGroup.objects.create(
            workspace=self.workspace, name="All", kind="all_members", createdBy=self.user,
        )
        grant = SourceGrant.objects.create(
            workspace=self.workspace, source=source, workspaceGroup=group, accessLevel="read", createdBy=self.user,
        )
        accepted = self.post(sourceIds=[source.id])
        self.assertEqual(accepted.status_code, 202, accepted.content)
        run = AgentRun.objects.get(pk=accepted.json()["agentRunId"])
        owner = leased_model_execution_fixture(self, run)
        context = fenced_start_fixture(run)["sharedMaterialContext"]
        digest = shared_material_context_digest(context)

        def validate(*, token=settings.INTERNAL_API_TOKEN, **changes):
            response = self.client.post(
                "/internal/model-runs/shared-material-context/validate",
                json.dumps({"schema": "runtime.shared_material_context.validate.v1",
                            "agentRunId": run.pk, "authorizationRef": run.authorization.pk,
                            "authorizationDigest": run.authorization.digest, "leaseOwner": owner,
                            "contextDigest": digest, **changes}),
                content_type="application/json", HTTP_X_INTERNAL_TOKEN=token,
            )
            return response.status_code

        self.assertEqual(validate(), 204)
        self.assertEqual(validate(token="invalid-token"), 401)
        self.assertEqual(validate(extra="unknown"), 400)
        self.assertEqual(validate(contextDigest="sha256:" + "0" * 64), 409)
        self.assertEqual(validate(authorizationDigest="sha256:" + "0" * 64), 409)
        self.assertEqual(validate(leaseOwner="worker:other:owner"), 409)
        with connection.cursor() as cursor:
            cursor.execute("UPDATE runtime.runtime_jobs SET lease_purpose='control'")
        self.assertEqual(validate(), 409)
        with connection.cursor() as cursor:
            cursor.execute("UPDATE runtime.runtime_jobs SET lease_purpose='execute'")
        source.name = "Current title"
        source.save(update_fields=["name"])
        self.assertEqual(validate(), 409)
        renamed = fenced_start_fixture(run)["sharedMaterialContext"]
        renamed_digest = shared_material_context_digest(renamed)
        self.assertEqual(validate(contextDigest=renamed_digest), 204)
        foreign_workspace = Workspace.objects.create(name="Foreign", createdBy=self.user)
        foreign_source = Source.objects.create(
            workspace=foreign_workspace, sourceType="fileTree", name=source.name, status="ready", createdBy=self.user,
        )
        foreign_context = {"sources": [{"sourceId": foreign_source.id, "name": source.name}]}
        self.assertEqual(validate(contextDigest=shared_material_context_digest(foreign_context)), 409)
        grant.delete()
        self.assertEqual(validate(contextDigest=renamed_digest), 409)
        self.assertNotIn("sharedMaterialContext", fenced_start_fixture(run))


    def test_model_bridge_revalidates_after_full_request_admission(self):
        from .http import internal_model

        source = Source.objects.create(
            workspace=self.workspace, sourceType="fileTree", name="Original name",
            status="ready", createdBy=self.user,
        )
        group = WorkspaceGroup.objects.create(
            workspace=self.workspace, name="All", kind="all_members", createdBy=self.user,
        )
        SourceGrant.objects.create(
            workspace=self.workspace, source=source, workspaceGroup=group, accessLevel="read", createdBy=self.user,
        )
        receipt = self.post(sourceIds=[source.pk])
        self.assertEqual(receipt.status_code, 202, receipt.content)
        run = AgentRun.objects.get(pk=receipt.json()["agentRunId"])
        owner = leased_model_execution_fixture(self, run)
        context = fenced_start_fixture(run)["sharedMaterialContext"]
        digest = shared_material_context_digest(context)
        prepared = {
            "schema": "prepared_prompt.v1",
            "systemPrompt": None,
            "messages": [
                {"messageId": internal_model._stable_session_event_id(
                    "workspace-material-message", [run.session_id, run.pk]),
                 "role": "user", "content": render_shared_material_message(context)},
                {"messageId": "user", "role": "user", "content": "Original question"},
            ],
            "toolDefinitions": [],
            "toolChoice": {"type": "none"},
            "maxOutputTokens": 64,
        }
        body = {
            "schema": "api.model.run.v1", "agentRunId": run.pk,
            "modelConfigRef": run.modelConfig_id, "authorizationRef": run.authorization.pk,
            "authorizationDigest": run.authorization.digest, "maxOutputTokens": 64,
            "preparedPrompt": prepared,
        }
        binding = {"leaseOwner": owner, "contextDigest": digest}

        def send(payload, accept="application/json"):
            return self.client.post(
                "/internal/model-runs", json.dumps(payload), content_type="application/json",
                HTTP_X_INTERNAL_TOKEN=settings.INTERNAL_API_TOKEN, HTTP_ACCEPT=accept,
            )

        def commit_request(request_id, purpose, messages, sequence):
            kind = "compaction_prompt" if purpose == "compaction" else "message"
            changes = json.dumps(
                [[index, {"kind": kind, "message": message}] for index, message in enumerate(messages)],
                ensure_ascii=False, sort_keys=True, separators=(",", ":"),
            )
            observations = {
                "baseSequence": sequence, "previousSequence": None,
                "observationCount": len(messages), "changes": changes,
                "dispatchMessageDigest": internal_model._dispatch_message_digest(messages),
            }
            event_id = internal_model._stable_session_event_id("model_request_started", [request_id])
            wire = {
                "type": "model_request_started", "sessionId": run.session_id,
                "agentRunId": run.pk, "eventId": event_id, "payload": {
                    "requestId": request_id, "purpose": purpose, "observations": observations,
                },
                "sequence": sequence,
            }
            observations["observationDigest"] = internal_model._observation_record_digest(sequence, wire, observations)
            return SessionEvent.objects.create(
                eventId=event_id,
                workspace=self.workspace,
                session=run.session,
                agent_run=run,
                sequence=sequence,
                agent_run_sequence=sequence,
                projects_to_agent_run_stream=False,
                createdAtMs=1,
                payload=wire,
            )

        main_id = "model_request:material-main"
        compact_id = "model_request:material-compaction"
        compact_messages = [{"messageId": "compaction", "role": "user", "content": "Summarize prior messages."}]
        commit_request(main_id, "main", prepared["messages"], 11)
        compact_event = commit_request(compact_id, "compaction", compact_messages, 12)
        self.assertEqual(send(body).status_code, 400)
        child = leased_subagent_job_fixture(run)
        self.assertEqual(send(body | child).status_code, 400)
        self.assertEqual(send(body | {"requestId": main_id}).status_code, 400)
        self.assertEqual(send(body | {"requestId": compact_id, "sharedMaterialContext": binding}).status_code, 400)
        self.assertEqual(send(body | {"requestId": compact_id}).status_code, 400)
        without_context = prepared | {"messages": prepared["messages"][1:]}
        self.assertEqual(send(body | {"requestId": main_id, "preparedPrompt": without_context,
                                      "sharedMaterialContext": binding}).status_code, 400)
        tampered = prepared | {"messages": [prepared["messages"][0] | {"content": "Other name"},
                                            prepared["messages"][1]]}
        self.assertEqual(send(body | {"requestId": main_id, "preparedPrompt": tampered,
                                      "sharedMaterialContext": binding}).status_code, 400)
        authorized = internal_model._validate_model_run
        compact_request = body | {"requestId": compact_id,
                                  "preparedPrompt": prepared | {"messages": compact_messages}}
        self.assertEqual(async_to_sync(authorized)(compact_request), run.modelConfig_id)
        with connection.cursor() as cursor:
            cursor.execute(
                'UPDATE public.app_core_sessionevent SET payload=%s::jsonb WHERE "eventId"=%s',
                [json.dumps(compact_event.payload | {"sequence": compact_event.sequence + 1}), compact_event.eventId],
            )
        wrong_sequence = send(compact_request)
        self.assertEqual((wrong_sequence.status_code, wrong_sequence.json()),
                         (400, {"error": "shared_material_context_binding_invalid"}))
        changed_messages = [compact_messages[0] | {"content": "A different compaction prompt."}]
        compact_event.payload["payload"]["observations"]["dispatchMessageDigest"] = (
            internal_model._dispatch_message_digest(changed_messages)
        )
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE public.app_core_sessionevent SET payload=%s::jsonb WHERE \"eventId\"=%s",
                [json.dumps(compact_event.payload), compact_event.eventId],
            )
        rejected = send(compact_request | {"preparedPrompt": prepared | {"messages": changed_messages}})
        self.assertEqual((rejected.status_code, rejected.json()),
                         (400, {"error": "shared_material_context_binding_invalid"}))

        request = body | {"requestId": main_id, "sharedMaterialContext": binding}
        accepted = send(request)
        self.assertEqual(accepted.status_code, 200, accepted.content)
        receipts = ModelRunLog.objects.filter(agentRunId=run.pk)
        logged = receipts.get()
        self.assertEqual(
            (logged.userId, logged.workspaceId, logged.modelConfig_id, logged.status),
            (self.user.pk, self.workspace.pk, run.modelConfig_id, "success"),
        )

        async def admit_then_rename(payload):
            model_ref = await authorized(payload)
            self.assertEqual(model_ref, run.modelConfig_id)
            await sync_to_async(Source.objects.filter(pk=source.pk).update)(name="Renamed during dispatch")
            return model_ref

        async def stream_frames(response):
            return b"".join([frame async for frame in response.streaming_content])

        with (
            patch.object(internal_model, "_validate_model_run", admit_then_rename),
            patch("app_core.model_adapter.fake_model_response") as fake,
        ):
            result = send(request)
            self.assertEqual(result.status_code, 502, result.content)
            self.assertEqual(result.json()["reasonType"], "shared_material_context_authority_denied")
            Source.objects.filter(pk=source.pk).update(name=source.name)
            stream = send(request, accept="text/event-stream")
            self.assertEqual(stream.status_code, 200)
            self.assertIn(b"shared_material_context_authority_denied", async_to_sync(stream_frames)(stream))
            fake.assert_not_called()

        current = fenced_start_fixture(run)["sharedMaterialContext"]
        self.assertNotEqual(shared_material_context_digest(current), digest)
        with patch("app_core.model_adapter.fake_model_response") as fake:
            stale_receipt = send(body | {"requestId": main_id, "sharedMaterialContext": {
                "leaseOwner": owner, "contextDigest": shared_material_context_digest(current),
            }})
            self.assertEqual(stale_receipt.status_code, 502, stale_receipt.content)
            self.assertEqual(stale_receipt.json()["reasonType"], "shared_material_context_authority_denied")
            fake.assert_not_called()
        self.assertEqual(receipts.get().pk, logged.pk)


class SharedSourceAdmissionTests(OperationFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.membership = WorkspaceMembership.objects.get(workspace=self.workspace, user=self.user)
        self.all_members = WorkspaceGroup.objects.create(
            workspace=self.workspace, name="All", kind="all_members", createdBy=self.user,
        )

    def source(self, *, workspace=None, status="ready"):
        return Source.objects.create(
            workspace=workspace or self.workspace, sourceType="fileTree", name="Documents",
            status=status, createdBy=self.user,
        )

    def grant(self, source, *, group=None, access="read"):
        return SourceGrant.objects.create(
            workspace=self.workspace, source=source, workspaceGroup=group or self.all_members,
            accessLevel=access, createdBy=self.user,
        )

    def source_object(self, source, path, *, object_type="file", status="ready", deleted_at=None):
        return SourceObject.objects.create(
            workspace=self.workspace, source=source, objectType=object_type, displayPath=path,
            displayName=path, sourceVersion="fixture", status=status, deletedAt=deleted_at,
        )

    def test_agent_only_member_can_pick_then_use_fixed_sources_without_browsing(self):
        WorkspaceFeaturePolicy.objects.create(group=self.all_members, items=["agent"])
        allowed = self.source()
        grant = self.grant(allowed, access="control")
        self.grant(self.source(status="processing"))
        self.source()  # ready but not granted
        base = f"/api/workspaces/{self.workspace.pk}"
        browser = f"{base}/sources/{allowed.pk}"
        picker = f"{base}/chat-sources"
        for url in (f"{base}/sources", browser + "/objects", browser + "/objects/index", browser + "/grants"):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.patch(browser, json.dumps({"name": "Rename"}),
                                           content_type="application/json").status_code, 404)
        invalid = self.client.get(picker + "?extra=1")
        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(Client().get(picker).status_code, 401)
        choices = self.client.get(picker)
        self.assertEqual(choices.status_code, 200)
        self.assertEqual(choices.json(), {
            "sources": [{"id": allowed.pk, "name": allowed.name, "status": "ready"}],
        })
        schema = api.get_openapi_schema()
        operation = schema["paths"]["/api/workspaces/{workspace_id}/chat-sources"]["get"]
        for response in (choices, invalid):
            declared = operation["responses"][response.status_code]["content"]["application/json"]["schema"]
            Draft202012Validator({**declared, "components": schema["components"]}).validate(response.json())

        WorkspaceChatPolicy.objects.create(group=self.all_members, revision=1,
                                           allow_source_switch=False, source_ids=[allowed.pk])
        self.assertEqual(self.client.get(picker).json(), {"sources": []})
        accepted = self.post()
        self.assertEqual(accepted.status_code, 202, accepted.content)
        run = AgentRun.objects.get(pk=accepted.json()["agentRunId"])
        self.assertEqual(shared_source_ids_for_run(run), (allowed.pk,))
        self.assertEqual(list(authorized_shared_sources(run)), [allowed])
        grant.delete()
        self.assertFalse(authorized_shared_sources(run).exists())
        self.membership.delete()
        self.assertEqual(self.client.get(picker).status_code, 404)

    def test_create_and_submit_freeze_sources_and_replay_by_set(self):
        first, second, unselected = self.source(), self.source(), self.source()
        first_grant = self.grant(first)
        self.grant(second, access="write")
        self.grant(unselected)
        group = WorkspaceGroup.objects.create(
            workspace=self.workspace, name="Research", kind="custom", createdBy=self.user,
        )
        group.members.add(self.membership)
        repeated_grant = self.grant(first, group=group)
        expected = tuple(sorted([first.pk, second.pk]))
        accepted = self.post(sourceIds=list(reversed(expected)))
        self.assertEqual(accepted.status_code, 202, accepted.content)
        run = AgentRun.objects.get(pk=accepted.json()["agentRunId"])
        self.assertEqual(shared_source_ids_for_run(run), expected)
        self.assertTrue(RunMaterialScope.objects.get(agent_run=run).personal_library)
        self.assertNotIn("sourceIds", run.authorization.payload)
        self.assertNotIn("sharedSourceIds", run.authorization.payload)

        first_file = self.source_object(first, "first.txt")
        second_file = self.source_object(second, "second.txt")
        self.source_object(first, "folder", object_type="directory")
        self.source_object(second, "processing.txt", status="processing")
        self.source_object(second, "gone.txt", status="deleted", deleted_at=timezone.now())
        self.source_object(unselected, "unselected.txt")
        self.assertCountEqual(authorized_shared_objects(run), [first_file, second_file])

        equivalent = self.post(sourceIds=list(expected))
        self.assertEqual(equivalent.json(), accepted.json())
        conflict = self.post(sourceIds=[first.pk, unselected.pk])
        self.assertEqual((conflict.status_code, conflict.json()), (409, {"error": "operation_conflict"}))
        first_grant.delete()
        repeated_grant.delete()
        self.assertEqual(list(authorized_shared_sources(run)), [second])
        self.assertEqual(list(authorized_shared_objects(run)), [second_file])
        self.assertEqual(self.post(sourceIds=list(expected)).json(), accepted.json())
        self.membership.delete()
        WorkspaceMembership.objects.create(workspace=self.workspace, user=self.user, role="member")
        self.assertFalse(authorized_shared_sources(run).exists())
        self.assertEqual(AgentRun.objects.count(), 1)
        self.schedule.assert_called_once()

    def test_execution_start_projects_only_the_current_selected_source_names(self):
        first, second, unselected = self.source(), self.source(), self.source()
        first.name = 'Policy "notes"'
        first.save(update_fields=["name"])
        second.name = "制度"
        second.save(update_fields=["name"])
        first_grant = self.grant(first)
        self.grant(second)
        self.grant(unselected)
        body = "  keep this original question \n"
        reply = self.post(text=body, sourceIds=[second.pk, first.pk])
        self.assertEqual(reply.status_code, 202, reply.content)
        run = AgentRun.objects.get(pk=reply.json()["agentRunId"])
        start = fenced_start_fixture(run)
        expected = [{"sourceId": source.id, "name": source.name} for source in sorted(
            (first, second), key=lambda source: source.id,
        )]
        self.assertEqual(start["sharedMaterialContext"], {"sources": expected})
        self.assertEqual(start["prompt"], run.prompt)
        self.assertEqual(start["sessionInstructions"], run.agent_instructions)
        self.assertEqual(start["turnId"], run.turn_id)
        self.assertNotIn("sharedMaterialContext", start["authorization"])
        first_grant.delete()
        self.assertEqual(fenced_start_fixture(run)["sharedMaterialContext"], {
            "sources": [{"sourceId": second.id, "name": second.name}],
        })
        empty = self.post(operationId="without-shared-material")
        empty_run = AgentRun.objects.get(pk=empty.json()["agentRunId"])
        self.assertNotIn("sharedMaterialContext", fenced_start_fixture(empty_run))

    def test_existing_session_only_accepts_readable_ready_sources(self):
        session = self.create().json()["sessionId"]
        url = f"{self.create_url}/{session}/messages"
        readable = self.source()
        self.grant(readable)
        processing = self.source(status="processing")
        self.grant(processing)
        denied = self.source()
        other = Workspace.objects.create(name="Other", createdBy=self.user)
        WorkspaceMembership.objects.create(workspace=other, user=self.user, role="member")
        foreign = self.source(workspace=other)

        for invalid in (new_source_id(), foreign.pk, denied.pk, processing.pk):
            with self.subTest(source_id=invalid):
                response = self.post(url=url, sourceIds=[readable.pk, invalid])
                self.assertEqual((response.status_code, response.json()), (404, {"error": "source_not_found"}))
        rejected_new = self.post(sourceIds=[denied.pk])
        self.assertEqual(rejected_new.status_code, 404, rejected_new.content)
        self.assertEqual(Session.objects.count(), 1)
        self.assertEqual(self.query().status_code, 404)
        self.assertFalse(AgentRun.objects.exists())
        self.assertFalse(AgentRunAuthorization.objects.exists())
        self.assertFalse(RunMaterialScope.objects.exists())
        self.schedule.assert_not_called()

        accepted = self.post(url=url, sourceIds=[readable.pk])
        self.assertEqual(accepted.status_code, 202, accepted.content)
        scope = RunMaterialScope.objects.get(agent_run_id=accepted.json()["agentRunId"])
        self.assertEqual(scope.shared_source_ids, [readable.pk])

    def test_admission_checks_the_grant_after_loading_the_execution_profile(self):
        source = self.source()
        grant = self.grant(source)

        def revoke():
            grant.delete()
            return PROFILE

        self.profile.side_effect = revoke
        rejected = self.post(sourceIds=[source.pk])
        self.assertEqual((rejected.status_code, rejected.json()), (404, {"error": "source_not_found"}))
        self.assertEqual(self.query().status_code, 404)
        self.assertFalse(Session.objects.exists())
        self.schedule.assert_not_called()

    def test_owner_access_follows_current_effective_source_permission(self):
        self.membership.role = "owner"
        self.membership.save(update_fields=["role"])
        source = self.source()
        accepted = self.post(sourceIds=[source.pk])
        self.assertEqual(accepted.status_code, 202, accepted.content)
        run = AgentRun.objects.get(pk=accepted.json()["agentRunId"])
        self.assertEqual(list(authorized_shared_sources(run)), [source])

        self.membership.role = "member"
        self.membership.save(update_fields=["role"])
        self.assertFalse(authorized_shared_sources(run).exists())

    def test_empty_and_omitted_sources_keep_the_historical_digest(self):
        accepted = self.post()
        self.assertEqual(accepted.status_code, 202, accepted.content)
        historical_fields = {
            "attachmentRefs": [], "modelConfigRef": self.model.pk, "projectId": None,
            "sessionId": "new", "tailAction": None, "text": "hello", "thinkingMode": None, "uploads": [],
        }
        expected = hashlib.sha256(json.dumps(
            historical_fields, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        ).encode()).hexdigest()
        receipt = HostedOperationReceipt.objects.get(agentRunId=accepted.json()["agentRunId"])
        self.assertEqual(receipt.requestDigest, expected)
        self.assertEqual(self.post(sourceIds=[]).json(), accepted.json())
        self.assertEqual(RunMaterialScope.objects.get(agent_run_id=receipt.agentRunId).shared_source_ids, [])

    def test_invalid_source_ids_are_rejected_at_request_boundary(self):
        source_id = new_source_id()
        for value in (None, source_id, [False], ["bad"], [source_id, source_id], [new_source_id() for _ in range(17)]):
            with self.subTest(value=value):
                response = self.post(sourceIds=value)
                self.assertEqual((response.status_code, response.json()), (400, {"error": "invalid_source_ids"}))
        self.assertFalse(Session.objects.exists())

    def test_multipart_source_selection_uses_cookie_csrf_and_documented_schema(self):
        first, second = self.source(), self.source()
        self.grant(first)
        self.grant(second)
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.user)
        token = client.get("/api/csrf").json()["csrfToken"]

        def upload(**headers):
            return client.post(self.submit_url, {
                "operationId": "multipart", "modelConfigRef": self.model.pk, "text": "read",
                "sourceIds": [first.pk, second.pk],
                "files": SimpleUploadedFile("note.txt", b"note", content_type="text/plain"),
            }, **headers)

        rejected = upload()
        self.assertEqual((rejected.status_code, rejected.json()), (403, {"error": "csrf_failed"}))
        accepted = upload(HTTP_X_CSRFTOKEN=token)
        self.assertEqual(accepted.status_code, 202, accepted.content)
        self.assertEqual(
            RunMaterialScope.objects.get(agent_run_id=accepted.json()["agentRunId"]).shared_source_ids,
            sorted([first.pk, second.pk]),
        )

        schema = api.get_openapi_schema()
        operation = schema["paths"]["/api/workspaces/{workspace_id}/sessions/{session_id}/messages"]["post"]
        content = operation["requestBody"]["content"]
        for content_type in ("application/json", "multipart/form-data"):
            request_schema = content[content_type]["schema"]
            self.assertNotIn("sourceIds", request_schema["required"])
            field_schema = Draft202012Validator(request_schema["properties"]["sourceIds"])
            self.assertTrue(field_schema.is_valid([first.pk, second.pk]))
            self.assertFalse(field_schema.is_valid([first.pk, first.pk]))
        for response in (accepted, rejected):
            response_schema = operation["responses"][response.status_code]["content"]["application/json"]["schema"]
            Draft202012Validator({**response_schema, "components": schema["components"]}).validate(response.json())


class SharedSourceScopeMigrationTests(TransactionTestCase):
    serialized_rollback = True

    def test_forward_migration_keeps_the_old_scope_and_frozen_authorization(self):
        old = [("app_core", "0067_merge_agent_run_cleanup_and_artifact_storage")]
        current = [("app_core", "0068_run_material_scope_shared_sources")]
        with isolated_migration_database(old) as database:
            before = MigrationExecutor(database).loader.project_state(old).apps

            def manager(name, app="app_core"):
                return before.get_model(app, name).objects.using(database.alias)

            user = manager("User", "auth").create(username="shared-source-migration")
            workspace = manager("Workspace").create(name="Existing", createdBy_id=user.pk)
            membership = manager("WorkspaceMembership").create(workspace=workspace, user_id=user.pk, role="owner")
            model = manager("ModelConfig").create(displayName="Existing model")
            with transaction.atomic(using=database.alias):
                session = manager("Session").create(workspace=workspace, owner_id=user.pk)
                environment = manager("SessionEnvironment").create(session=session)
                session.current_environment = environment
                session.save(update_fields=["current_environment"])
                run = manager("AgentRun").create(
                    workspace=workspace, session=session, environment=environment,
                    user_id=user.pk, modelConfig=model, membership_ref=membership.pk, prompt="accepted",
                )
            manager("RunMaterialScope").create(agent_run=run, personal_library=True)
            frozen = {"schema": "agent_run.authorization.v2"}, "sha256:" + "a" * 64, "historic-signature"
            manager("AgentRunAuthorization").create(
                agent_run=run, payload=frozen[0], digest=frozen[1], signature=frozen[2],
            )
            MigrationExecutor(database).migrate(current)
            after = MigrationExecutor(database).loader.project_state(current).apps
            scope_model = after.get_model("app_core", "RunMaterialScope")
            scope = scope_model.objects.using(database.alias).get(agent_run_id=run.pk)
            self.assertTrue(scope.personal_library)
            self.assertEqual(scope.shared_source_ids, [])
            authorization_model = after.get_model("app_core", "AgentRunAuthorization")
            authorization = authorization_model.objects.using(database.alias).get(agent_run_id=run.pk)
            self.assertEqual((authorization.payload, authorization.digest, authorization.signature), frozen)
