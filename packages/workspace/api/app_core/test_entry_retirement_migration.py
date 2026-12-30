"""Upgrade real historical tables in disposable PostgreSQL databases."""
from datetime import timedelta
from hashlib import sha256
from uuid import uuid4

from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, TransactionTestCase
from django.utils import timezone

from .migration_authorization_fixtures import historical_digest, historical_signature
from .migration_testing import isolated_migration_database, migrate_current


PREVIOUS = [("app_core", "0111_workspace_model_quotas")]
WORK = [("app_core", "0112_retire_issues")]
PRESERVED = (
    "WorkspaceMembership", "ModelConfig", "AgentRun", "AgentRunAuthorization", "SessionEnvironment",
    "AgentRunEnvironmentRelease", "SessionEvent", "SessionAssetLink", "HostedOperationReceipt",
    "UserLibraryObject", "SourceObject", "Artifact", "ModelRunLog",
)


class EntryRetirementMigrationTests(TransactionTestCase):
    serialized_rollback = True

    def rows(self, name):
        return self.apps.get_model("app_core", name).objects.using(self.db.alias)

    def snapshot(self):
        return {name: list(self.rows(name).order_by("pk").values()) for name in PRESERVED}

    def assert_cleaned(self):
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1 FROM pg_database WHERE datname=%s", [self.db.alias])
            self.assertIsNone(cursor.fetchone())

    def seed_run(self, purpose):
        self.apps = MigrationExecutor(self.db).loader.project_state(PREVIOUS).apps
        self.user = self.apps.get_model("auth", "User").objects.using(self.db.alias).create(username="owner")
        self.workspace = self.rows("Workspace").create(createdBy=self.user, name="Existing")
        member = self.rows("WorkspaceMembership").create(workspace=self.workspace, user=self.user, role="owner")
        config = self.rows("ModelConfig").create(displayName="Historical model")
        with transaction.atomic(using=self.db.alias):
            session = self.rows("Session").create(workspace=self.workspace, owner=self.user,
                                                  purpose=purpose, title="Historical session")
            environment = self.rows("SessionEnvironment").create(session=session)
            self.rows("Session").filter(pk=session.pk).update(current_environment=environment)
        run = self.rows("AgentRun").create(session=session, workspace=self.workspace, user=self.user,
            environment=environment, membership_ref=member.pk, modelConfig=config, status="completed",
            prompt="Historical input", completedAt=timezone.now())
        payload = {
            "schema": "workspace.agent_run_authorization.v2", "id": "grant",
            "workspaceId": self.workspace.pk, "sessionId": session.pk, "userId": str(self.user.pk),
            "agentRunId": run.pk, "modelConfigRef": config.pk,
        }
        if purpose != "interactive":
            payload.update(schema="workspace.agent_run_authorization.v3",
                           executionPolicy={"purpose": purpose, "deadlineAtMs": 123456})
        grant = self.rows("AgentRunAuthorization").create(
            id="grant", agent_run=run, payload=payload, digest=historical_digest(payload),
            signature=historical_signature(payload, "migration-fixture"))
        self.rows("AgentRunEnvironmentRelease").create(agent_run=run, environment=environment,
            authorization_digest=grant.digest, controller_epoch=1, controller_lease_digest="sha256:" + "1" * 64)
        self.rows("SessionEvent").create(workspace=self.workspace, session=session, agent_run=run,
            sequence=1, agent_run_sequence=1, projects_to_agent_run_stream=True, eventId="event:input",
            createdAtMs=1, payload={
                "schemaVersion": "session.event.v1", "eventVersion": 1, "eventId": "event:input",
                "sessionId": session.pk, "turnId": run.turn_id, "agentRunId": run.pk,
                "sequence": 1, "type": "user_message", "createdAtMs": 1,
                "payload": {"messageId": "message:input", "text": run.prompt, "attachments": []},
            })
        receipt = dict(agentRunId=run.pk, modelConfig=config, status="success", totalTokens=2**32)
        self.rows("ModelRunLog").create(**receipt)
        self.rows("ModelRunLog").create(**receipt, admittedAt=run.createdAt, workspaceId=self.workspace.pk,
            userId=self.user.pk, sharedQuotaIds=["shared"], estimatedTokens=123, requestFingerprint="a" * 64,
            receiptDigest="f" * 64, quotaCleanupAt=run.completedAt + timedelta(days=1))
        return run

    def test_issue_upgrade_preserves_history_files_and_explicit_selections(self):
        with isolated_migration_database(PREVIOUS, route_current_models=True) as self.db:
            run = self.seed_run("interactive")
            old = ["inbox", "myIssues", "reviews", "favorites", "teamHome",
                   "teamIssues", "teamProjects", "teamViews", "teamLoops"]
            menus = [(None, None), ([], []), (old, []), (["extensions", *old, "library"], ["extensions", "library"])]
            for idx, (menu, _) in enumerate(menus):
                self.rows("Workspace").create(name=str(idx), createdBy=self.user, navigation_items=menu)
            group = self.rows("WorkspaceGroup").create(workspace=self.workspace, createdBy=self.user, name="Group")
            self.rows("WorkspaceFeaturePolicy").create(group=group, items=["agent", "reviews", "library"], revision=8)
            self.rows("UserWorkspaceGuideState").create(workspace=self.workspace, user=self.user,
                dismissedAt=run.createdAt, manualSteps={"issue": True, "materials": False})
            issue = self.rows("Issue").create(workspace=self.workspace, creator=self.user, title="Removed")
            event = self.rows("IssueEvent").create(issue=issue, actor=self.user, type="created")
            self.rows("IssueNotification").create(event=event, recipient=self.user, issueTitle=issue.title, kind="assigned")
            execution = self.rows("IssueExecution").create(issue=issue, issuer=self.user,
                session=run.session, agent_run=run, issueVersion=1, issueTitle=issue.title)
            self.rows("HostedOperationReceipt").create(workspace=self.workspace, user=self.user,
                command="submitMessage", operationId="accepted", requestDigest="d" * 64,
                sessionId=run.session_id, agentRunId=run.pk, turnId=run.turn_id)
            file = dict(displayName="file.txt", contentType="text/plain", contentGeneration=1,
                        sizeBytes=4, sha256="sha256:" + "a" * 64)
            item = self.rows("UserLibraryObject").create(owner=self.user, objectKind="file",
                status="ready", storageKey="original", **file)
            material = self.rows("IssueMaterial").create(issue=issue, attachedBy=self.user,
                assetKind="userLibraryObject", assetId=item.pk, **file)
            self.rows("SessionAssetLink").create(workspace=self.workspace, session=run.session,
                attachedBy=self.user, userLibraryObject=item, capturedOwnerKind="userLibraryObject",
                capturedOwnerId=item.pk, capturedDisplayName=item.displayName, capturedContentType=item.contentType,
                capturedContentGeneration=1, capturedSizeBytes=item.sizeBytes, capturedSha256=item.sha256)
            artifact = self.rows("Artifact").create(workspace=self.workspace, createdBy=self.user,
                session=run.session, agent_run=run, status="published", publishedAt=run.completedAt,
                storageKey="result", storageVersionId="version-1", storageWriteStarted=True,
                safeFilename="file.txt", **file)
            result = self.rows("IssueDeliverable").create(issue=issue, execution=execution,
                agent_run=run, author=self.user, recipient=self.user, revision=1,
                summary="Retired deliverable", artifacts=[{"artifactId": artifact.pk, **file}])
            self.rows("IssueDeliverableResponse").create(deliverable=result, actor=self.user, action="accept")

            self.rows("AgentRun").update(status="running")
            with self.assertRaisesRegex(RuntimeError, "execution_not_drained"):
                MigrationExecutor(self.db).migrate(WORK)
            self.rows("AgentRun").update(status="completed")
            ledger = self.rows("ModelRunLog").filter(estimatedTokens__isnull=False)
            ledger.update(status="pending")
            with self.assertRaisesRegex(RuntimeError, "run_or_usage_unresolved"):
                MigrationExecutor(self.db).migrate(WORK)
            ledger.update(status="success")
            self.rows("IssueMaterial").update(assetId="unknown")
            with self.assertRaisesRegex(RuntimeError, "material_owner_invalid"):
                MigrationExecutor(self.db).migrate(WORK)
            self.assertTrue(self.rows("Issue").filter(pk=issue.pk).exists())
            self.assertEqual(self.rows("Workspace").get(name="2").navigation_items, old)
            self.rows("IssueMaterial").filter(pk=material.pk).update(assetId=item.pk)

            before = self.snapshot()
            history = self.rows("Session").values().get()
            self.apps = MigrationExecutor(self.db).migrate(WORK).apps
            self.assertEqual(self.snapshot(), before)
            self.assertEqual(self.rows("Session").values().get(), history)
            for idx, (_, expected) in enumerate(menus):
                self.assertEqual(self.rows("Workspace").get(name=str(idx)).navigation_items, expected)
            policy = self.rows("WorkspaceFeaturePolicy").get()
            self.assertEqual((policy.items, policy.revision), (["agent", "library"], 8))
            guide = self.rows("UserWorkspaceGuideState").get()
            self.assertEqual((guide.manualSteps, guide.dismissedAt), ({"materials": False}, run.createdAt))
            self.assertFalse(any("issue" in table for table in self.db.introspection.table_names()))
            self.apps = migrate_current(self.db)
            for previous_run in before["AgentRun"]:
                previous_run.update(allocation_state="legacy", lease_token=None, lease_expires_at=None)
            self.client.force_login(get_user_model().objects.get(pk=self.user.pk))
            search = f"/api/workspaces/{self.workspace.pk}/search"
            response = self.client.get(search, {"query": result.summary})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["matches"], [])
            found = self.client.get(search, {"query": item.displayName}).json()["matches"]
            self.assertEqual([hit["id"] for hit in found], [f"userLibraryObject:{item.pk}"])
            self.assertIn("/library/", found[0]["href"])
            response = self.client.post(f"/api/workspaces/{self.workspace.pk}/issues/{issue.pk}/executions",
                {"version": 1, "modelConfigRef": run.modelConfig_id, "operationId": "accepted"},
                content_type="application/json")
            self.assertEqual(response.status_code, 404)
            self.assertEqual(self.snapshot(), before)
        self.assert_cleaned()

    def test_retired_private_history_never_becomes_interactive(self):
        target = [("app_core", "0113_retire_agent_run_api")]
        with isolated_migration_database(PREVIOUS, route_current_models=True) as self.db:
            run = self.seed_run("agentRunApi")
            source = self.rows("Source").create(workspace=self.workspace, createdBy=self.user,
                name="Shared", sourceType="upload", status="ready")
            asset = self.rows("SourceObject").create(workspace=self.workspace, source=source,
                objectType="file", displayName="original.txt", displayPath="/original.txt", status="ready",
                sizeBytes=4, sha256="sha256:" + "e" * 64, storageKey="shared-file", sourceVersion="version-1")
            token = "app-" + "x" * 24
            credential = self.rows("AgentRunApiCredential").create(workspace=self.workspace, user=self.user,
                membership_ref=run.membership_ref, modelConfig=run.modelConfig, name="Former key",
                sourceObjectRefs=[asset.pk], secretDigest=sha256(token.encode()).hexdigest(), encryptedSecret="fixture")
            conversation = self.rows("AgentRunApiConversation").create(credential=credential, sessionId=run.session_id)
            operation = self.rows("AgentRunApiOperation").create(credential=credential, sessionId=run.session_id,
                agentRunId=run.pk, conversationId=conversation.pk, operationId=f"{int(run.completedAt.timestamp())}.{uuid4()}",
                requestDigest="e" * 64,
                deadlineAt=run.completedAt, expiresAt=run.completedAt + timedelta(days=1),
                deliveryLeaseUntil=run.completedAt + timedelta(hours=1), runStatus="completed", cleanupStatus="retained")
            self.rows("AgentRunApiOperation").create(credential=None, sessionId="already-purged",
                agentRunId="purged-run", operationId="cleaned", requestDigest="a" * 64,
                deadlineAt=run.completedAt, expiresAt=run.completedAt + timedelta(days=1),
                deliveryClosedAt=run.completedAt, runStatus="completed", cleanupStatus="completed")
            with transaction.atomic(using=self.db.alias):
                visible = self.rows("Session").create(workspace=self.workspace, owner=self.user, title="Visible")
                env = self.rows("SessionEnvironment").create(session=visible)
                self.rows("Session").filter(pk=visible.pk).update(current_environment=env)

            self.apps = MigrationExecutor(self.db).migrate(WORK).apps
            with self.assertRaisesRegex(RuntimeError, "execution_not_drained"):
                MigrationExecutor(self.db).migrate(target)
            receipt = self.rows("AgentRunApiOperation").filter(pk=operation.pk)
            receipt.update(deliveryLeaseUntil=None, deliveryClosedAt=run.completedAt, sessionId=visible.pk)
            with self.assertRaisesRegex(RuntimeError, "operation_not_settled_or_invalid"):
                MigrationExecutor(self.db).migrate(target)
            receipt.update(sessionId=run.session_id, runStatus="failed")
            with self.assertRaisesRegex(RuntimeError, "operation_not_settled_or_invalid"):
                MigrationExecutor(self.db).migrate(target)
            # The client disconnected before it could observe the completed Run.
            receipt.update(runStatus="running")
            private = self.rows("Session").filter(pk=run.session_id)
            private.update(purpose="interactive")
            with self.assertRaisesRegex(RuntimeError, "operation_not_settled_or_invalid"):
                MigrationExecutor(self.db).migrate(target)
            private.update(purpose="agentRunApi")
            self.assertTrue(self.rows("AgentRunApiCredential").filter(pk=credential.pk).exists())
            self.assertEqual(self.rows("Session").get(pk=run.session_id).purpose, "agentRunApi")

            before = self.snapshot()
            sessions = {row["id"]: row for row in self.rows("Session").values()}
            sessions[run.session_id]["purpose"] = "retired"
            self.apps = MigrationExecutor(self.db).migrate(target).apps
            self.assertEqual(self.snapshot(), before)
            self.assertEqual({row["id"]: row for row in self.rows("Session").values()}, sessions)
            self.assertFalse(any("agentrunapi" in table for table in self.db.introspection.table_names()))
            with self.db.cursor() as cursor:
                cursor.execute("SELECT proname FROM pg_proc WHERE proname LIKE 'agent_run_api_session_%'")
                self.assertEqual(cursor.fetchall(), [])
            with self.assertRaises(IntegrityError):
                self.rows("Session").filter(pk=run.session_id).update(purpose="interactive")
            with self.assertRaises(IntegrityError):
                self.rows("AgentRunEnvironmentRelease").filter(agent_run_id=run.pk).delete()

            self.apps = migrate_current(self.db)
            for previous_run in before["AgentRun"]:
                previous_run.update(allocation_state="legacy", lease_token=None, lease_expires_at=None)
            self.client.force_login(get_user_model().objects.get(pk=self.user.pk))
            workspace_path = f"/api/workspaces/{self.workspace.pk}"
            sessions = self.client.get(f"{workspace_path}/sessions").json()["sessions"]
            self.assertEqual([row["id"] for row in sessions], [visible.pk])
            for query, expected in (("Historical session", []), ("Visible", [visible.pk])):
                response = self.client.get(f"{workspace_path}/sessions/search", {"query": query})
                self.assertEqual(response.status_code, 200)
                self.assertEqual([hit["sessionId"] for hit in response.json()["matches"]], expected)
            steps = self.client.get(f"{workspace_path}/guide").json()["guide"]["steps"]
            self.assertFalse(next(step["completed"] for step in steps if step["id"] == "conversation"))
            response = self.client.get(f"/api/sessions/{visible.pk}/outputs")
            self.assertEqual(response.status_code, 200)
            response = self.client.get(f"/api/sessions/{run.session_id}/outputs")
            self.assertEqual(response.status_code, 404)
            self.assertEqual(response.json(), {"error": "session_not_found"})
            response = self.client.get(f"{workspace_path}/presentation/events", {"sessionId": visible.pk})
            self.assertEqual(response.status_code, 200)
            async_to_sync(response.aclose)()
            response = self.client.get(f"{workspace_path}/presentation/events", {"sessionId": run.session_id})
            self.assertEqual(response.status_code, 404)
            self.assertEqual(response.json(), {"error": "presentation_scope_not_found"})

            external = Client(headers={"Authorization": f"Bearer {token}", "Idempotency-Key": operation.operationId})
            prefix = "/api/v1/agent"
            for path, body in (
                ("execute", {"prompt": "Historical input"}),
                ("messages", {"prompt": "Another message", "conversationId": conversation.pk}),
                (f"conversations/{conversation.pk}/close", {}),
                (f"executions/{run.pk}/cancel", {}),
            ):
                response = external.post(f"{prefix}/{path}", body, content_type="application/json")
                self.assertEqual(response.status_code, 404, path)
            self.assertEqual(external.get(f"{prefix}/operations/{operation.operationId}").status_code, 404)
            self.assertEqual(self.client.get(f"{workspace_path}/api-credentials").status_code, 404)
            self.assertEqual(self.snapshot(), before)
        self.assert_cleaned()
