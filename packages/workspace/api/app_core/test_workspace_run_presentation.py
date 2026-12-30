"""A refresh reads the accepted Web run without a Runtime-owned projection."""

import asyncio
import json
from unittest.mock import patch

from asgiref.sync import async_to_sync
from django.test import TransactionTestCase, override_settings

from .models import AgentRun, SessionEvent
from .test_hosted_operations import OperationFixture
from .transcript_contract import valid_transcript_structure
from .workspace_run_lease import claim_workspace_run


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
                        frames.append(json.loads(next(line[6:] for line in frame.splitlines() if line.startswith("data: "))))
                        if frame.startswith("id: "):
                            return frames, frame.splitlines()[0][4:]
                self.fail("no committed checkpoint")
            finally:
                await response.aclose()

        return async_to_sync(consume)()

    def test_snapshot_and_resume_show_current_then_cancelled_without_runtime(self):
        accepted = self.post()
        self.assertEqual(accepted.status_code, 202, accepted.content)
        session_id = accepted.json()["sessionId"]
        run_id = accepted.json()["agentRunId"]
        base = f"/api/sessions/{session_id}"
        with patch("app_core.runtime_client._request_transcript_read", side_effect=AssertionError("unexpected Runtime read")):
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
        self.profile.assert_not_called()
        self.schedule.assert_not_called()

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
        with override_settings(WORKSPACE_EXECUTOR="runtime"):
            accepted = self.post()
        run = AgentRun.objects.get(pk=accepted.json()["agentRunId"])
        SessionEvent.objects.create(
            eventId="prior-event", workspace=self.workspace, session=run.session, agent_run=run,
            sequence=1, agent_run_sequence=1, projects_to_agent_run_stream=True, createdAtMs=1,
            payload={"type": "model_request_started", "turnId": run.turn_id, "payload": {}},
        )
        path = f"/api/sessions/{run.session_id}/transcript"
        with patch("app_core.http.workspaces.request_transcript_page", side_effect=RuntimeError("offline")):
            for params in ({}, {"sourceHighWater": "0", "projectionGeneration": "old"}):
                response = self.client.get(path, params)
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.json(), {"error": "transcript_page_unavailable"})
