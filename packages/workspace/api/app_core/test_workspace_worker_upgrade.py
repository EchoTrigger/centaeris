"""Cut over a PostgreSQL database without starting its previous executors."""
from datetime import timedelta
import hashlib
from io import StringIO
import json
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, connection, transaction
from django.test import TestCase
from django.utils import timezone

from .agent_run_authorization_factory import create_agent_run_authorization
from .models import (
    AgentRun, AgentRunEnvironmentRelease, ModelRunLog, Session, SessionEvent, WorkspaceSnapshotObject, WorkspaceSnapshotUpload,
)
from .transcript_validation import TranscriptRuntimeError
from .runtime_schema_test_helpers import isolate_runtime_schema
from .session_event import project_committed_agent_run
from .test_hosted_operations import OperationFixture
from .testing import create_session
from .workspace_transcript import stream_transcript_content
from .workspace_chat import append_locked, sealed_chat_history
from .workspace_run_lease import claim_workspace_run


# Columns used by the upgrade in the last shipped Runtime schema. Runtime
# creates these outside Django migrations, so an empty database lacks them.
_RUNTIME = """
CREATE SCHEMA runtime;
CREATE TABLE runtime.runtime_jobs(job_id text PRIMARY KEY, status text NOT NULL,
    lease_owner text, lease_expires_at_ms bigint);
CREATE TABLE runtime.runtime_turn_supplement_queues(accepting bigint, entries_json text);
CREATE TABLE runtime.resource_claims(expires_at_ms bigint);
CREATE TABLE runtime.question_waiters(checkpoint_id text);
CREATE TABLE runtime.resident_sandboxes(instance_id text);
CREATE TABLE runtime.prewarm_slots(host_id text);
CREATE TABLE runtime.environment_retirements(allocation_execution_id text, instance_id text,
    environment_id text, state text);
CREATE TABLE runtime.environment_creation_attempts(allocation_execution_id text, instance_id text, state text);
CREATE TABLE runtime.execution_instances(execution_id text, instance_id text, environment_id text);
CREATE TABLE runtime.agent_run_cleanup_receipts(agent_run_id text, instance_id text, environment_id text,
    controller_epoch bigint, authorization_digest text, cleanup_complete boolean, physical_removed boolean);
"""


def prepare():
    output = StringIO()
    call_command("prepare_workspace_worker", stdout=output)
    return output.getvalue().strip()


def finished_stage(run):
    from .workspace_snapshot_publication import key_digest

    prefix = f"workspaces/{run.workspace_id}/sessions/{run.session_id}/snapshots/1/"
    key = prefix + "a" * 64 + ".snapshot"
    temp = prefix + ".centaeris-immutable-abcdefgh.tmp"
    final = WorkspaceSnapshotObject.objects.create(
        keyDigest=key_digest(key), storageKey=key, session=run.session, kind="snapshot", registered=True,
    )
    now = timezone.now()
    temporary = WorkspaceSnapshotObject.objects.create(
        keyDigest=key_digest(temp), storageKey=temp, session=run.session, kind="temporary",
        registered=True, state="collected", collectedAt=now,
    )
    return WorkspaceSnapshotUpload.objects.create(
        id="b" * 32, finalObject=final, temporaryObject=temporary, agent_run=run,
        jobId=f"agent_run.lifecycle:{run.pk}", leaseOwner="worker:original-owner",
        authorizationDigest=run.authorization.digest, finalPublicationToken=final.publicationToken,
        temporaryPublicationToken=temporary.publicationToken, state="staged", finishedAt=now,
    )


class WorkerUpgradeTests(OperationFixture, TestCase):
    def setUp(self):
        super().setUp()
        isolate_runtime_schema(self)

    def test_fresh_install_and_pending_worker_survive_retry(self):
        self.assertEqual(prepare(), "workspace_worker_ready")
        receipt = self.post().json()
        queued = AgentRun.objects.get(pk=receipt["agentRunId"])
        self.assertEqual(queued.allocation_state, "neverAllocated")
        self.assertEqual(queued.status, "queued")
        self.assertEqual(self.post().json(), receipt)
        self.assertEqual(AgentRun.objects.filter(session=queued.session).count(), 1)
        self.assertEqual(prepare(), "workspace_worker_ready")
        with connection.cursor() as cursor:
            cursor.execute("SELECT to_regnamespace('runtime')")
            self.assertIsNone(cursor.fetchone()[0])
        self.assertEqual(claim_workspace_run().run_id, receipt["agentRunId"])
        self.assertIsNone(claim_workspace_run())
        self.assertEqual(AgentRun.objects.get().allocation_state, "neverAllocated")

    def test_failure_does_not_retire_or_replay_pending_work(self):
        with connection.cursor() as cursor:
            cursor.execute(_RUNTIME)
            cursor.execute("INSERT INTO runtime.runtime_jobs VALUES ('old','running','previous',1)")
            cursor.execute("INSERT INTO runtime.question_waiters VALUES ('checkpoint')")
            cursor.execute("INSERT INTO runtime.runtime_turn_supplement_queues VALUES (0,'[{}]')")
            cursor.execute("INSERT INTO runtime.environment_creation_attempts VALUES ('work','vm','dispatched')")
            with self.assertRaisesRegex(CommandError, "jobs=1, questions=1, supplements=1, allocations=1"):
                prepare()
            cursor.execute("SELECT status, lease_owner FROM runtime.runtime_jobs")
            self.assertEqual(cursor.fetchone(), ("running", "previous"))
            cursor.execute("UPDATE runtime.runtime_jobs SET status='queued'")
            self.assertEqual(cursor.rowcount, 1)
        self.assertIsNone(claim_workspace_run())

    def test_idle_runtime_must_reconcile_its_own_standby_before_upgrade(self):
        with connection.cursor() as cursor:
            cursor.execute(_RUNTIME)
            cursor.execute("INSERT INTO runtime.prewarm_slots VALUES ('old-host')")
            with self.assertRaisesRegex(CommandError, "prewarm=1"):
                prepare()
            cursor.execute("SELECT host_id FROM runtime.prewarm_slots")
            self.assertEqual(cursor.fetchall(), [("old-host",)])
            # Simulate the old host completing its own reconciliation.
            cursor.execute("DELETE FROM runtime.prewarm_slots WHERE host_id='old-host'")
            self.assertEqual(prepare(), "workspace_worker_ready")

    def test_stage_needs_a_drained_released_run_and_both_publication_identities(self):
        session = create_session(workspace=self.workspace, owner=self.user)
        run = AgentRun.objects.create(workspace=self.workspace, session=session, user=self.user,
                                      modelConfig=self.model, prompt="before", status="running")
        create_agent_run_authorization(run, image_digest="sha256:" + "a" * 64)
        append_locked(run,
            ("agent_run_started", {"userObjective": run.prompt}),
            ("user_message", {"messageId": "before", "text": run.prompt}),
            ("assistant_message", {"messageId": "answer", "modelMarkdown": "ok", "status": "done"}),
            ("agent_run_completed", {"doneReason": "finalized"}))
        project_committed_agent_run(run, expected_status="completed")
        AgentRunEnvironmentRelease.objects.create(
            agent_run=run, environment=run.environment, controller_epoch=1,
            controller_lease_digest="sha256:" + "0" * 64, authorization_digest=run.authorization.digest,
        )
        upload = finished_stage(run)
        row = WorkspaceSnapshotUpload.objects.filter(pk=upload.pk)
        objects = WorkspaceSnapshotObject.objects.order_by("pk")
        before = row.values().get(), list(objects.values())
        with self.assertRaisesRegex(CommandError, "uploads=1, missingRuntime=1"):
            prepare()
        with connection.cursor() as cursor:
            cursor.execute(_RUNTIME)
            with self.assertRaisesRegex(CommandError, "releases=1, uploads=1"):
                prepare()
            cursor.execute("INSERT INTO runtime.agent_run_cleanup_receipts VALUES (%s,NULL,%s,1,%s,true,false)",
                           [run.pk, run.environment_id, run.authorization.digest])
            # A replacement owner can use a finished stage until the lifecycle job drains.
            cursor.execute("INSERT INTO runtime.runtime_jobs VALUES (%s,'running','replacement',1)", [upload.jobId])
            with self.assertRaisesRegex(CommandError, "jobs=1, uploads=1"):
                prepare()
            cursor.execute("DELETE FROM runtime.runtime_jobs WHERE job_id=%s", [upload.jobId])
        other = create_session(workspace=self.workspace, owner=self.user)
        for target, changes in (
            (row, {"state": "streaming"}), (row, {"finishedAt": None}), (row, {"jobId": "unknown"}),
            (row, {"authorizationDigest": "sha256:" + "0" * 64}),
            (row, {"finalPublicationToken": "c" * 32}), (row, {"temporaryPublicationToken": "d" * 32}),
            (objects.filter(pk=upload.finalObject_id), {"registered": False}),
            (objects.filter(pk=upload.finalObject_id), {"session": other}),
            (objects.filter(pk=upload.temporaryObject_id), {"state": "live", "collectedAt": None}),
        ):
            with self.subTest(changes=changes), transaction.atomic():
                target.update(**changes)
                with self.assertRaisesRegex(CommandError, "uploads=1"):
                    prepare()
                transaction.set_rollback(True)
        for _ in range(2):
            self.assertEqual(prepare(), "workspace_worker_ready")
            self.assertEqual((row.values().get(), list(objects.values())), before)

    def test_legacy_turns_must_follow_their_recorded_boundaries(self):
        def sealed(*, changes=None, recovered=False):
            session = create_session(workspace=self.workspace, owner=self.user)
            run = AgentRun.objects.create(workspace=self.workspace, session=session, user=self.user,
                                          modelConfig=self.model, prompt="before", status="completed")
            facts = (
                ("agent_run_started", run.turn_id, {"userObjective": run.prompt}),
                ("user_message", run.turn_id, {"messageId": "before", "text": run.prompt}),
                ("turn_supplement", "turn-123-a-1", {"messageId": "more", "message": "more"}),
                ("agent_run_execution_ended", run.turn_id,
                 {"outcome": "lost", "retryable": True, "lastCheckpointId": "checkpoint"}),
                ("agent_run_execution_started", run.turn_id, {}),
                ("model_request_started", "turn-124-a-2", {}),
                ("assistant_message", "turn-124-a-2", {"messageId": "answer", "modelMarkdown": "ok", "status": "done"}),
                ("agent_run_execution_ended", run.pk, {"outcome": "completed"}),
                ("agent_run_completed", run.pk, {"doneReason": "finalized"}),
            )
            if recovered:
                facts = (*facts[:-2], facts[-1])
            for i, (kind, turn, data) in enumerate(facts, 1):
                event_id = f"event:{run.pk}:{i}"
                SessionEvent.objects.create(
                    eventId=event_id, session=session, agent_run=run, workspace=self.workspace,
                    sequence=i, agent_run_sequence=i, createdAtMs=1,
                    projects_to_agent_run_stream=kind not in (
                        "agent_run_execution_started", "agent_run_execution_ended", "model_request_started"),
                    payload={"schemaVersion": "session.event.v1", "eventVersion": 1, "eventId": event_id,
                             "sessionId": session.pk, "agentRunId": run.pk, "turnId": (changes or {}).get(i, turn),
                             "sequence": i, "createdAtMs": 1, "type": kind, "payload": data},
                )
            return sealed_chat_history(session.pk)

        self.assertTrue(sealed())
        self.assertTrue(sealed(changes={4: "turn-123-a-1"}))
        self.assertTrue(sealed(recovered=True))
        self.assertFalse(sealed(recovered=True, changes={8: "another-run"}))
        for i, invalid in ((4, "unknown"), (6, "unbound"), (7, "turn-123-a-1"),
                           (8, "turn-124-a-2"), (9, "turn-124-a-2")):
            with self.subTest(sequence=i):
                self.assertFalse(sealed(changes={i: invalid}))

    def test_sealed_history_is_preserved_and_old_claims_cannot_resume(self):
        session = create_session(workspace=self.workspace, owner=self.user)
        run = AgentRun.objects.create(workspace=self.workspace, session=session, user=self.user,
                                      modelConfig=self.model, prompt="before", status="running")
        create_agent_run_authorization(run, image_digest="sha256:" + "a" * 64)
        with connection.cursor() as cursor:
            cursor.execute(_RUNTIME)
            cursor.execute("INSERT INTO runtime.runtime_jobs VALUES ('old','succeeded',NULL,NULL)")
            with self.assertRaisesRegex(CommandError, "runs=1"):
                prepare()
            answer = "历史" * 4000
            append_locked(run,
                ("agent_run_started", {"userObjective": run.prompt}),
                ("user_message", {"messageId": "before", "text": run.prompt}),
                ("tool_call", {"callId": "past", "toolName": "read_material"}),
                ("tool_result", {"callId": "past", "toolName": "read_material",
                                 "summary": "Read", "outputByteLength": 0, "resultState": "successWithOutput"}),
                ("assistant_message", {"messageId": "answer", "modelMarkdown": answer, "status": "done"}),
                ("agent_run_completed", {"doneReason": "finalized"}))
            project_committed_agent_run(run, expected_status="completed")
            AgentRunEnvironmentRelease.objects.create(
                agent_run=run, environment=run.environment, controller_epoch=1,
                controller_lease_digest="sha256:" + "0" * 64, authorization_digest=run.authorization.digest,
            )
            with self.assertRaisesRegex(CommandError, "releases=1"):
                prepare()
            cursor.execute("INSERT INTO runtime.agent_run_cleanup_receipts VALUES (%s,NULL,%s,1,%s,true,false)",
                           [run.pk, run.environment_id, run.authorization.digest])
            receipt = ModelRunLog.objects.create(agentRunId=run.pk, modelConfig=self.model, status="pending")
            with self.assertRaisesRegex(CommandError, "modelCalls=1"):
                prepare()
            receipt.refresh_from_db()
            self.assertEqual(receipt.status, "pending")
            ModelRunLog.objects.filter(pk=receipt.pk).update(status="success", promptTokens=8,
                                                            completionTokens=2, totalTokens=12)
            before = list(run.events.order_by("sequence").values())
            for _ in range(2):
                self.assertEqual(prepare(), "workspace_worker_ready")
            for sql in ("INSERT INTO runtime.runtime_jobs VALUES ('new','queued',NULL,NULL)",
                        "UPDATE runtime.runtime_jobs SET status='leased', lease_owner='previous'"):
                with self.assertRaises(IntegrityError), transaction.atomic():
                    cursor.execute(sql)
            cursor.execute("SELECT * FROM runtime.runtime_jobs")
            self.assertEqual(cursor.fetchall(), [("old", "succeeded", None, None)])
        receipt.refresh_from_db()
        self.assertEqual((receipt.promptTokens, receipt.completionTokens, receipt.totalTokens), (8, 2, 12))
        self.assertEqual(list(run.events.order_by("sequence").values()), before)
        path = f"/api/sessions/{session.pk}/transcript"
        with patch("urllib.request.urlopen", side_effect=AssertionError("old executor")):
            page = self.client.get(path).json()
            tool, = (block for block in page["blocks"] if block["body"]["kind"] == "tool")
            sequence = tool["orderKey"]["sourceSequence"]
            binding, = self.client.get(path + "/citations", {"sequence": sequence}).json()["bindings"]
            self.assertEqual(binding["sourceToolCallId"], "past")
            self.assertEqual(binding["snapshot"]["agentRunId"], run.pk)
            ref = page["blocks"][-1]["body"]["content"]["sourceRef"]
            content = self.client.get(path + "/content", {
                **ref, "offset": "0", "projectionGeneration": page["projectionGeneration"],
            }).json()
            self.assertEqual(content["content"], answer)
            run.events.filter(payload__type="assistant_message").delete()
            with self.assertRaisesRegex(CommandError, "history=1"):
                prepare()
            self.assertEqual(self.client.get(path).status_code, 503)

    def test_historical_child_scope_content_and_retention(self):
        from .models import TranscriptOutputCapture, TranscriptOutputChunk
        session = create_session(workspace=self.workspace, owner=self.user)
        run = AgentRun.objects.create(workspace=self.workspace, session=session, user=self.user,
                                      modelConfig=self.model, prompt="before", status="running")
        create_agent_run_authorization(run, image_digest="sha256:" + "a" * 64)
        append_locked(run,
            ("agent_run_started", {"userObjective": run.prompt}),
            ("user_message", {"messageId": "before", "text": run.prompt}),
            ("tool_result", {"callId": "capture", "toolName": "shell", "resultState": "successWithOutput",
                             "modelContent": "private\0body", "fullOutputPath": "old.log", "outputStartByte": 0,
                             "outputByteLength": 7, "summary": "private", "outputComplete": True}),
            ("assistant_message", {"messageId": "answer", "modelMarkdown": "ok", "status": "done"}),
            ("agent_run_completed", {"doneReason": "finalized"}))
        project_committed_agent_run(run, expected_status="completed")
        AgentRunEnvironmentRelease.objects.create(
            agent_run=run, environment=run.environment, controller_epoch=1,
            controller_lease_digest="sha256:" + "0" * 64, authorization_digest=run.authorization.digest,
        )
        capture = TranscriptOutputCapture.objects.create(
            event=run.events.get(payload__type="tool_result"), executionId="execution",
            sha256="sha256:" + hashlib.sha256(b"private").hexdigest(), byteLength=7, chunkSize=65536,
        )
        TranscriptOutputChunk.objects.create(capture=capture, index=0, data=b"private", sha256=capture.sha256)
        packet = {
            "run_context": {"sessionId": session.pk, "branchId": "child", "turnId": "first",
                            "parentTurnId": run.turn_id, "parentAgentRef": {"agentRunId": run.pk},
                            "agentRef": {"agentId": "agent"}},
            "task_brief": {"objective": "Inspect"},
        }
        metadata = {"schema": "agent_tool_work_packet_v1", "sessionId": session.pk, "parentTurnId": run.turn_id,
                    "childTurnId": "first", "childSessionId": "child", "subagentId": "agent",
                    "runtimeJobId": "subagent.run:old", "toolCallId": "tool"}
        with connection.cursor() as cursor:
            cursor.execute(_RUNTIME)
            cursor.execute("""
                ALTER TABLE runtime.runtime_jobs ADD session_id text, ADD job_kind text,
                    ADD payload_ref text, ADD branch_id text, ADD created_at_ms bigint, ADD updated_at_ms bigint;
                CREATE TABLE runtime.subagent_job_bindings(
                    job_id text REFERENCES runtime.runtime_jobs(job_id) ON DELETE CASCADE,
                    parent_agent_run_id text, child_session_id text);
                CREATE TABLE runtime.external_context_objects(object_id text, schema_version text, object_kind text,
                    source_provider_id text, source_tool_name text, content text, metadata_json text);
                CREATE TABLE runtime.session_message_history_heads(session_id text, message_id text, position bigint,
                    current_record_id text, is_original_user_request boolean, retired boolean);
                CREATE TABLE runtime.session_message_history_entries(session_id text, record_id text, entry_json text);
            """)
            cursor.execute("INSERT INTO runtime.agent_run_cleanup_receipts VALUES (%s,NULL,%s,1,%s,true,false)",
                           [run.pk, run.environment_id, run.authorization.digest])
            cursor.execute("INSERT INTO runtime.runtime_jobs VALUES ('subagent.run:old','succeeded',NULL,NULL,"
                           "%s,'subagent.run','packet',%s,1,2)", [session.pk, run.turn_id])
            cursor.execute("INSERT INTO runtime.subagent_job_bindings VALUES ('subagent.run:old',%s,'child')", [run.pk])
            cursor.execute("INSERT INTO runtime.external_context_objects VALUES ('packet','external_context.v1',"
                           "'subagent_work_packet','centaeris.core','spawn_agent',%s,%s)",
                           [json.dumps(packet), json.dumps(metadata)])
            for pos, (role, msg, text) in enumerate((
                    ("User", "msg:child:first:driver_user", "Inspect"), ("System", "system", "private"),
                    ("Assistant", "answer", "Result"), ("User", "msg:child:other:driver_user", "other"),
                    ("Assistant", "other-answer", "Other result")), 1):
                meta = {"message_semantic_kind": "user_request"} if role == "User" else {}
                original = {"message_id": msg, "created_at_ms": pos, "role": role, "content": text, "metadata": meta}
                semantics = {"kind": "plain"}
                wire = json.dumps([original, semantics], sort_keys=True, separators=(",", ":"))
                ref = "sha256:" + hashlib.sha256(b"centaeris.session_history_entry.v1\x00" + wire.encode()).hexdigest()
                entry = {"recordId": ref, "modelSemantics": semantics,
                         "message": {"messageId": msg, "role": role, "content": text, "createdAtMs": pos, "metadata": meta}}
                cursor.execute("INSERT INTO runtime.session_message_history_heads VALUES ('child',%s,%s,%s,%s,false)",
                               [msg, pos, ref, role == "User"])
                cursor.execute("INSERT INTO runtime.session_message_history_entries VALUES ('child',%s,%s)",
                               [ref, json.dumps(entry)])
            self.assertEqual(prepare(), "workspace_worker_ready")
            base = f"/api/sessions/{session.pk}"
            listing = base + "/subagents"
            detail = listing + "/subagent.run%3Aold"
            self.assertEqual(self.client.get(listing).json()["agents"][0]["prompt"], "Inspect")
            result = self.client.get(detail)
            self.assertEqual(result.status_code, 200, result.content)
            self.assertEqual([m["content"] for m in result.json()["messages"]], ["Inspect", "Result"])
            cursor.execute("UPDATE runtime.session_message_history_entries "
                           "SET entry_json=replace(entry_json,'Result','tampered')")
            self.assertEqual(self.client.get(detail).status_code, 503)
            cursor.execute("UPDATE runtime.subagent_job_bindings SET child_session_id='other'")
            self.assertEqual(self.client.get(listing).status_code, 503)
            with patch("urllib.request.urlopen", side_effect=AssertionError("unexpected network")) as old:
                self.assertEqual(self.client.delete(base).status_code, 503)
                old.assert_not_called()
            self.assertIsNone(Session.objects.get(pk=session.pk).purgedAt)
            self.assertIsNone(Session.objects.get(pk=session.pk).purgeRequestedAt)
            self.assertEqual(run.events.count(), 5)

            # A partially restored archive must roll back even if the owner and
            # release checks passed and the public erase had already started.
            cursor.execute("UPDATE runtime.subagent_job_bindings SET child_session_id='child'")
            cursor.execute("UPDATE runtime.session_message_history_entries "
                           "SET entry_json=replace(entry_json,'tampered','Result')")
            self.assertEqual(self.client.delete(base).status_code, 503)
            self.assertIsNone(Session.objects.get(pk=session.pk).purgeRequestedAt)
            capture.refresh_from_db()
            self.assertIsNone(capture.purgedAt)
            self.assertTrue(capture.chunks.exists())
            self.assertEqual(self.client.get(detail).status_code, 200)

            # Complete the synthetic archive and repair its deliberately broken
            # ownership. Only the explicit owner request may now erase it.
            cursor.execute("""
                ALTER TABLE runtime.runtime_jobs ADD output_refs_json text NOT NULL DEFAULT '[]';
                ALTER TABLE runtime.resource_claims ADD session_id text;
                CREATE TABLE runtime.transcript_projection_heads(session_id text);
                CREATE TABLE runtime.runtime_events(session_id text);
                CREATE TABLE runtime.session_runtime_snapshots(session_id text);
                CREATE TABLE runtime.session_model_input_images(session_id text);
                CREATE TABLE runtime.checkpoints(session_id text);
                CREATE TABLE runtime.dead_letters(session_id text);
                CREATE TABLE runtime.external_context_links(session_id text, object_id text);
                CREATE TABLE runtime.session_source_checkpoints(session_id text);
                CREATE TABLE runtime.session_source_mutations(session_id text);
                INSERT INTO runtime.external_context_links VALUES ('child','shared'), ('other','shared');
                INSERT INTO runtime.external_context_objects(object_id) VALUES ('shared');
                INSERT INTO runtime.session_message_history_entries VALUES ('other','keep','private');
            """)
            self.assertEqual(self.client.get(detail).status_code, 200)
            upload = finished_stage(run)
            stage = WorkspaceSnapshotUpload.objects.filter(pk=upload.pk)
            stage.update(finishedAt=None)
            self.assertEqual(self.client.delete(base).status_code, 503)
            self.assertIsNone(Session.objects.get(pk=session.pk).purgeRequestedAt)
            stage.update(finishedAt=upload.finishedAt)
            cursor.execute("UPDATE runtime.agent_run_cleanup_receipts SET cleanup_complete=false")
            self.assertEqual(self.client.delete(base).status_code, 503)
            self.assertIsNone(Session.objects.get(pk=session.pk).purgeRequestedAt)
            self.assertEqual(self.client.get(detail).status_code, 200)
            cursor.execute("UPDATE runtime.agent_run_cleanup_receipts SET cleanup_complete=true")
            receipt = ModelRunLog.objects.create(agentRunId=run.pk, modelConfig=self.model, status="success",
                                                 promptTokens=8, completionTokens=2, totalTokens=12)
            self.assertEqual(self.client.delete(base).json(), {"deleted": True})
            self.assertEqual(self.client.delete(base).json(), {"deleted": True})
            self.assertEqual(stage.get().state, "staged")
            session.refresh_from_db()
            run.refresh_from_db()
            receipt.refresh_from_db()
            self.assertEqual((session.status, session.title, run.prompt), ("deleted", "", ""))
            self.assertIsNotNone(session.purgedAt)
            self.assertEqual(run.events.filter(projects_to_agent_run_stream=True).get().payload["type"], "agent_run_completed")
            capture.refresh_from_db()
            self.assertIsNotNone(capture.purgedAt)
            self.assertFalse(capture.chunks.exists())
            self.assertNotIn("private", str(capture.event.payload))
            self.assertEqual((receipt.promptTokens, receipt.completionTokens, receipt.totalTokens), (8, 2, 12))
            self.assertTrue(AgentRunEnvironmentRelease.objects.filter(agent_run=run).exists())
            cursor.execute("SELECT session_id,entry_json FROM runtime.session_message_history_entries")
            self.assertEqual(cursor.fetchall(), [("other", "private")])
            cursor.execute("SELECT object_id FROM runtime.external_context_objects")
            self.assertEqual(cursor.fetchall(), [("shared",)])
            cursor.execute("SELECT session_id,object_id FROM runtime.external_context_links")
            self.assertEqual(cursor.fetchall(), [("other", "shared")])
            cursor.execute("SELECT count(*) FROM runtime.subagent_job_bindings")
            self.assertEqual(cursor.fetchone(), (0,))
            self.assertEqual(prepare(), "workspace_worker_ready")

        self.assert_expired_stage_reclaimed(upload)

    def assert_expired_stage_reclaimed(self, upload):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from django.core.files.storage import default_storage

        from .models import StorageCleanupRetry
        from .workspace_snapshot_gc import collect_workspace_snapshot_gc

        key = upload.finalObject.storageKey
        row = WorkspaceSnapshotUpload.objects.filter(pk=upload.pk)
        with TemporaryDirectory() as media, self.settings(MEDIA_ROOT=media):
            path = Path(media) / key
            path.parent.mkdir(parents=True)
            path.write_bytes(b"retired snapshot")
            cutoff = timezone.now() + timedelta(days=1)

            def assert_blocked(*, stage_present=True):
                for dry_run in (True, False):
                    report = collect_workspace_snapshot_gc(cutoff, dry_run)
                    self.assertEqual(report.failures, [])
                    self.assertEqual(report.blocked, [key])
                    self.assertEqual(row.exists(), stage_present)
                    self.assertEqual(path.read_bytes(), b"retired snapshot")

            for change in ({"finishedAt": None}, {"state": "streaming"}, {"temporaryPublicationToken": "c" * 32},
                           {"finalPublicationToken": "d" * 32}, {"finishedAt": cutoff + timedelta(days=1)}):
                with self.subTest(change=change), transaction.atomic():
                    row.update(**change)
                    assert_blocked()
                    transaction.set_rollback(True)
            with connection.cursor() as cursor:
                cursor.execute("UPDATE runtime.agent_run_cleanup_receipts SET cleanup_complete=false")
                assert_blocked()
                cursor.execute("UPDATE runtime.agent_run_cleanup_receipts SET cleanup_complete=true")
            with transaction.atomic():
                WorkspaceSnapshotObject.objects.filter(pk=upload.finalObject_id).update(storageKey=key + ".invalid")
                assert_blocked()
                transaction.set_rollback(True)
            other = create_session(workspace=self.workspace, owner=self.user)

            def add_reference():
                Session.objects.filter(pk=other.pk).update(
                    workspaceStorageKey=key, workspaceGeneration=1, workspaceSnapshotSizeBytes=16,
                    workspaceExpandedSizeBytes=16, workspaceFileCount=1, workspaceSnapshotSha256="sha256:" + "a" * 64,
                    workspaceLastAdvancedAgentRun=upload.agent_run,
                )

            with transaction.atomic():
                add_reference()
                assert_blocked()
                transaction.set_rollback(True)
            plan = collect_workspace_snapshot_gc(cutoff, dry_run=True)
            self.assertEqual(plan.planned, [key])
            self.assertTrue(path.exists())
            self.assertEqual(row.get().state, "staged")

            def assert_reclaimed():
                report = collect_workspace_snapshot_gc(cutoff, dry_run=False)
                self.assertEqual(report.failures, [])
                self.assertEqual(report.cleaned, [key])
                self.assertFalse(path.exists())
                self.assertFalse(row.exists())
                self.assertFalse(WorkspaceSnapshotObject.objects.filter(pk=upload.temporaryObject_id).exists())
                self.assertEqual(collect_workspace_snapshot_gc(cutoff, dry_run=False).cleaned, [])

            with transaction.atomic():
                assert_reclaimed()
                transaction.set_rollback(True)

            path.write_bytes(b"retired snapshot")
            with patch.object(default_storage, "delete", side_effect=OSError("unlink failed")):
                failed = collect_workspace_snapshot_gc(cutoff, dry_run=False)
            self.assertEqual(failed.failures, [f"{key}: unlink failed"])
            self.assertFalse(row.exists())
            retry = StorageCleanupRetry.objects.get(storageKey=key)
            self.assertEqual((retry.state, retry.cleanupAttempts), ("failed", 1))
            with patch("django.utils.timezone.now", return_value=retry.nextCleanupAt):
                with transaction.atomic():
                    add_reference()
                    assert_blocked(stage_present=False)
                    retry.refresh_from_db()
                    self.assertEqual((retry.state, retry.cleanupAttempts), ("failed", 1))
                    transaction.set_rollback(True)
                assert_reclaimed()
            retry.refresh_from_db()
            self.assertEqual((retry.state, retry.cleanupAttempts), ("cleaned", 2))
            self.assertEqual(retry.publicationToken, upload.finalPublicationToken)

    async def test_stale_generation_never_opens_a_legacy_stream(self):
        with patch("httpx.AsyncClient") as legacy:
            with self.assertRaises(TranscriptRuntimeError):
                await anext(stream_transcript_content("session", 1, "retired", [], 1024))
            legacy.assert_not_called()
