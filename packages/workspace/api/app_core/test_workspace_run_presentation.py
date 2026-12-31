"""A refresh reads the accepted Web run without a Runtime-owned projection."""

import asyncio
import json
from unittest.mock import patch

from asgiref.sync import async_to_sync
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from .chat_tools import execute_tool
from .models import AgentRun, SessionEvent
from .test_hosted_operations import OperationFixture
from .testing import deliver_chat_answer
from .transcript_contract import valid_transcript_structure
from .presentation_stream import PresentationScope, parse_cursor
from .transcript_validation import _valid_transcript_page_content, _valid_transcript_patch_content
from .workspace_chat import append_text, begin_chat_locked, finish_chat
from .workspace_run_lease import WorkspaceLeaseLost, claim_workspace_run, guard_workspace_run


def begin_chat(lease):
    with guard_workspace_run(lease) as run:
        return begin_chat_locked(run)


@override_settings(WORKSPACE_EXECUTOR="worker")
class WorkspaceRunPresentationTests(OperationFixture, TransactionTestCase):
    serialized_rollback = True

    def refresh(self, session_id, cursor=""):
        response = self.client.get(
            f"/api/workspaces/{self.workspace.id}/presentation/events",
            {"sessionId": session_id}, HTTP_LAST_EVENT_ID=cursor,
        )
        self.assertEqual(response.status_code, 200)

        async def consume():
            frames = []
            try:
                async with asyncio.timeout(8):
                    async for raw in response:
                        frame = raw.decode()
                        if frame.startswith(":"):
                            continue
                        frames.append(json.loads(next(line[6:] for line in frame.split("\n") if line.startswith("data: "))))
                        if frame.startswith("id: "):
                            return frames, frame.split("\n")[0][4:]
                self.fail("no committed checkpoint")
            finally:
                await response.aclose()

        return async_to_sync(consume)()

    def _messages(self, session_id, cursor=""):
        frames, latest = self.refresh(session_id, cursor)
        page = next(frame["page"] for frame in frames if frame["kind"] in ("snapshot", "patches"))
        if cursor:
            self.assertTrue(valid_transcript_structure("patches", page))
            after = parse_cursor(PresentationScope(self.workspace.id, session_id), cursor)["sourceHighWater"]
            self.assertTrue(_valid_transcript_patch_content(page, {"afterSourceHighWater": after}))
        else:
            self.assertTrue(valid_transcript_structure("page", page))
            self.assertTrue(_valid_transcript_page_content(page))
        return frames, page, latest

    def test_progress_then_terminal_and_tool_followup_without_runtime(self):
        accepted = self.post().json()
        session = accepted["sessionId"]
        run = accepted["agentRunId"]
        with patch("urllib.request.urlopen", side_effect=AssertionError("unexpected Runtime")):
            lease = claim_workspace_run(run)
            self.assertEqual(begin_chat(lease), [{"role": "user", "content": "hello"}])
            append_text(lease, "你")
            _, snapshot, cursor = self._messages(session)
            user, draft = snapshot["blocks"]
            self.assertEqual(user["presentation"]["agentRunId"], run)
            self.assertEqual(draft["body"]["content"]["inlineContent"], "你")
            self.assertEqual(draft["body"]["status"], "running")
            append_text(lease, "好")
            _, updates, cursor = self._messages(session, cursor)
            changed, = updates["patches"][0]["upserts"]
            self.assertEqual(changed["orderKey"], draft["orderKey"])
            self.assertEqual(changed["blockId"], draft["blockId"])
            self.assertEqual(changed["body"]["content"]["inlineContent"], "你好")
            deliver_chat_answer(lease, "你好")
            self.assertEqual(finish_chat(lease, True).status, "completed")
            frames, updates, _ = self._messages(session, cursor)
            self.assertEqual(frames[-1]["agentRun"]["status"], "completed")
            sealed = updates["patches"][0]
            self.assertEqual(sealed["removals"][0]["blockId"], draft["blockId"])
            self.assertEqual(sealed["upserts"][0]["body"]["status"], "completed")
            with self.assertRaises(WorkspaceLeaseLost):
                finish_chat(lease, True)

            follow = self.post(f"{self.create_url}/{session}/messages", operationId="second", text="count")
            self.assertEqual(follow.status_code, 202, follow.content)
            other = claim_workspace_run(follow.json()["agentRunId"])
            self.assertEqual(begin_chat(other), [
                {"role": "user", "content": "hello"}, {"role": "assistant", "content": "你好"},
                {"role": "user", "content": "count"},
            ])
            args = {"text": "one\ufefftwo\u0085three"}
            for _ in range(2):
                result = execute_tool(other, "op", "count_words", args, {}, lambda run: None)
                self.assertEqual(result, "2")
            with self.assertRaises(ValueError):
                execute_tool(other, "op", "count_words", {"text": "changed"}, {}, lambda run: None)
            append_text(other, "two")
            deliver_chat_answer(other, "two")
            finish_chat(other, True)
            frames, snapshot, _ = self._messages(session)
            self.assertEqual([block["body"]["kind"] for block in snapshot["blocks"]],
                             ["userText", "assistantText", "userText", "tool", "assistantText"])
            self.assertEqual([frame["detail"]["kind"] for frame in frames if frame["kind"] == "operation"],
                             ["call", "result"])
            self.assertEqual(self.client.get(f"/api/sessions/{session}/transcript").json(), snapshot)
            output = self.client.get(f"/api/sessions/{session}/transcript/content", {
                **snapshot["blocks"][3]["body"]["outputRef"], "offset": "0",
                "projectionGeneration": snapshot["projectionGeneration"],
            })
            self.assertEqual(output.status_code, 200, output.content)
            self.assertEqual(output.json()["content"], "2")
            self.assertEqual(SessionEvent.objects.filter(session_id=session, payload__type="agent_run_completed").count(), 2)

    def test_cancel_with_progress_revokes_writes_and_keeps_one_terminal(self):
        accepted = self.post().json()
        session, run = accepted["sessionId"], accepted["agentRunId"]
        lease = claim_workspace_run(run)
        begin_chat(lease)
        append_text(lease, "partial")
        for _ in range(2):
            cancelled = self.client.post(f"/api/sessions/{session}/agent-runs/{run}/cancel")
            self.assertEqual(cancelled.status_code, 200, cancelled.content)
            self.assertEqual(cancelled.json()["status"], "cancelled")
        with self.assertRaises(WorkspaceLeaseLost):
            append_text(lease, "late")
        with self.assertRaises(WorkspaceLeaseLost):
            finish_chat(lease, True)
        self.assertEqual(SessionEvent.objects.filter(agent_run_id=run, payload__type="agent_run_interrupted").count(), 1)
        frames, page, _ = self._messages(session)
        self.assertEqual(frames[-1]["agentRun"]["status"], "cancelled")
        self.assertEqual(page["blocks"][1]["body"]["content"]["inlineContent"], "partial")

    def test_fail_before_start_and_interrupted_claim_do_not_repeat_a_turn(self):
        receipt = self.post().json()
        lease = claim_workspace_run(receipt["agentRunId"])
        self.assertEqual(finish_chat(lease, False).status, "failed")
        session = receipt["sessionId"]
        self.assertEqual(self.post(f"{self.create_url}/{session}/messages", operationId="again").status_code, 202)
        live = claim_workspace_run()
        self.assertEqual(begin_chat(live), [{"role": "user", "content": "hello"}])
        AgentRun.objects.filter(pk=live.run_id).update(lease_expires_at=timezone.now())
        replacement = claim_workspace_run(live.run_id)
        self.assertEqual(begin_chat(replacement), [{"role": "user", "content": "hello"}])
        with self.assertRaises(WorkspaceLeaseLost):
            append_text(live, "late")
        finish_chat(replacement, False)
        self.assertEqual(SessionEvent.objects.filter(session_id=session, payload__type="user_message").count(), 2)

    def test_referenced_answer_is_bound_to_the_session_and_revision(self):
        accepted = self.post().json()
        session = accepted["sessionId"]
        lease = claim_workspace_run(accepted["agentRunId"])
        begin_chat(lease)
        text = "中" * 349525 + "x"  # Exactly 1 MiB, including split UTF-8 boundaries.
        append_text(lease, text)
        deliver_chat_answer(lease, text)
        finish_chat(lease, True)
        with patch("urllib.request.urlopen", side_effect=AssertionError("unexpected Runtime")):
            frames, page, _ = self._messages(session)
            self.assertEqual("".join(frame["range"]["content"] for frame in frames if frame["kind"] == "content"), text)
            ref = page["blocks"][-1]["body"]["content"]["sourceRef"]
            path = f"/api/sessions/{session}/transcript/content"
            query = {**ref, "projectionGeneration": page["projectionGeneration"], "offset": "0"}
            response = self.client.get(path, query)
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(response.json()["endOffset"], "65535")
            for field, value in (("offset", "1"), ("revision", "1"), ("byteLength", "100")):
                self.assertEqual(self.client.get(path, {**query, field: value}).status_code, 409)
            second = self.create().json()["sessionId"]
            generation = self.client.get(f"/api/sessions/{second}/transcript").json()["projectionGeneration"]
            self.assertEqual(self.client.get(f"/api/sessions/{second}/transcript/content",
                {**query, "projectionGeneration": generation}).status_code, 409)

    def test_snapshot_and_resume_show_current_then_cancelled_without_runtime(self):
        accepted = self.post()
        self.assertEqual(accepted.status_code, 202, accepted.content)
        session_id = accepted.json()["sessionId"]
        run_id = accepted.json()["agentRunId"]
        base = f"/api/sessions/{session_id}"
        with patch("urllib.request.urlopen", side_effect=AssertionError("unexpected Runtime read")):
            first, cursor = self.refresh(session_id)
            self.assertEqual(first[-1]["agentRun"]["status"], "queued")
            page = next(frame["page"] for frame in first if frame["kind"] == "snapshot")
            self.assertTrue(valid_transcript_structure("page", page))
            self.assertEqual(page["blocks"], [])
            self.assertEqual(page["resumeCursors"], [])
            self.assertEqual(self.client.get(base + "/transcript").json(), page)

            self.assertIsNotNone(claim_workspace_run(run_id))
            active = self.client.get(base + "/transcript/active-agent-run", {"sourceHighWater": "0"}).json()
            self.assertEqual(active["agentRun"]["status"], "running")
            self.assertEqual(active["pendingSupplements"], [])
            claimed, cursor = self.refresh(session_id, cursor)
            self.assertEqual(claimed[-1]["agentRun"]["status"], "running")
            patches = next(frame["page"] for frame in claimed if frame["kind"] == "patches")
            self.assertTrue(valid_transcript_structure("patches", patches))
            params = {"afterSourceHighWater": "0", "projectionGeneration": page["projectionGeneration"]}
            self.assertEqual(self.client.get(base + "/transcript/patches", params).json(), patches)

            cancelled = self.client.post(base + f"/agent-runs/{run_id}/cancel")
            self.assertEqual(cancelled.status_code, 200, cancelled.content)
            for resume in ("", cursor):
                final, _ = self.refresh(session_id, resume)
                self.assertEqual(final[-1]["agentRun"]["agentRunId"], run_id)
                self.assertEqual(final[-1]["agentRun"]["status"], "cancelled")
                self.assertIsNotNone(final[-1]["agentRun"]["completedAt"])
                self.assertFalse(any(frame.get("activity") == "preserving" for frame in final))
        self.assertFalse(AgentRun.objects.exclude(allocation_state="neverAllocated").exists())

    def test_stale_or_nonexistent_cursor_does_not_acknowledge_a_blank_page(self):
        session_id = self.create().json()["sessionId"]
        path = f"/api/sessions/{session_id}/transcript"
        generation = self.client.get(path).json()["projectionGeneration"]
        for params in (
            {"projectionGeneration": "stale", "sourceHighWater": "0"},
            {"projectionGeneration": generation, "sourceHighWater": "0", "olderCursor": "invalid"},
        ):
            response = self.client.get(path, params)
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.json(), {"error": "transcript_view_invalidated"})

    def test_history_without_its_projection_is_not_reported_as_an_empty_session(self):
        from .testing import create_session
        run = AgentRun.objects.create(
            workspace=self.workspace, user=self.user, modelConfig=self.model, prompt="unsealed",
            session=create_session(workspace=self.workspace, owner=self.user), status="completed",
        )
        SessionEvent.objects.create(
            eventId="prior-event", workspace=self.workspace, session=run.session, agent_run=run,
            sequence=1, agent_run_sequence=1, projects_to_agent_run_stream=True, createdAtMs=1,
            payload={"type": "model_request_started", "turnId": run.turn_id, "payload": {}},
        )
        path = f"/api/sessions/{run.session_id}/transcript"
        with patch("urllib.request.urlopen", side_effect=AssertionError("unexpected network")):
            for params in ({}, {"sourceHighWater": "0", "projectionGeneration": "old"}):
                response = self.client.get(path, params)
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.json(), {"error": "transcript_page_unavailable"})
