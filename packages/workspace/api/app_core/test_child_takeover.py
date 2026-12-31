"""Session projection must not hold the run lock while waiting on the Session."""
from concurrent.futures import ThreadPoolExecutor
import time

from django.db import connection, transaction
from django.test import TransactionTestCase

from .chat_dispatch import ChatDispatch
from .models import AgentRun, Session, SessionEvent
from .session_event import project_committed_agent_run
from .test_quota_dispatch import create_model
from .test_workspace_run_lease import WebRunFixture
from .workspace_run_lease import claim_workspace_run


class ProjectionConcurrencyTests(WebRunFixture, TransactionTestCase):
    serialized_rollback = True

    def test_terminal_projection_waits_for_session_without_blocking_child_run_checks(self):
        self.model = create_model(self.workspace)
        run = self.submit()
        dispatch = ChatDispatch(claim_workspace_run(run.pk))
        dispatch.start(tools=False)
        dispatch.reserve("a" * 64)
        dispatch.receive({
            "op": "settle", "status": "success", "error": "", "usage": {"total_tokens": 12},
            "response": {"output": [{"type": "message", "role": "assistant",
                                     "content": [{"type": "output_text", "text": "Done"}]}]},
        })
        dispatch.finish(True)
        terminal = SessionEvent.objects.get(agent_run=run, payload__type="agent_run_completed")

        def project():
            try:
                return project_committed_agent_run(run, "completed").status
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic(), connection.cursor() as cursor:
                Session.objects.filter(pk=run.session_id).update(latestAttentionSequence=0)
                writer = pool.submit(project)
                deadline = time.monotonic() + 5
                while True:
                    cursor.execute("SELECT EXISTS (SELECT 1 FROM pg_locks WHERE NOT granted "
                                   "AND pg_backend_pid()=ANY(pg_blocking_pids(pid)))")
                    if cursor.fetchone()[0]:
                        break
                    if writer.done():
                        self.fail(f"projection did not wait for the Session: {writer.result()}")
                    self.assertLess(time.monotonic(), deadline, "projection never waited for the Session")
                    time.sleep(.01)
                self.assertEqual(AgentRun.objects.select_for_update(nowait=True).get(pk=run.pk).status, "completed")
            self.assertEqual(writer.result(timeout=5), "completed")
        run.refresh_from_db()
        self.assertEqual(run.session.latestAttentionSequence, terminal.sequence)
