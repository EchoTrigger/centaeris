import hashlib
import json

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, TestCase, TransactionTestCase
from django.utils import timezone
from jsonschema import Draft202012Validator

from api.ninja_api import api

from .migration_testing import isolated_migration_database
from .models import (
    AgentRun,
    AgentRunAuthorization,
    HostedOperationReceipt,
    RunMaterialScope,
    Session,
    Source,
    SourceGrant,
    SourceObject,
    Workspace,
    WorkspaceGroup,
    WorkspaceMembership,
    new_source_id,
)
from .shared_source_scope import authorized_shared_objects, authorized_shared_sources, shared_source_ids_for_run
from .test_hosted_operations import OperationFixture, PROFILE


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
