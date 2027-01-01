"""Exercise local pipe pressure independently of upstream response timing."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
from threading import Event
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from .management.commands import run_chat_worker as worker


class ChatWorkerTests(IsolatedAsyncioTestCase):
    async def test_worker_receives_only_configured_toolchain_and_no_host_secrets(self):
        process = SimpleNamespace(returncode=0, wait=AsyncMock())
        ambient = {"WORKSPACE_LOCAL_ROOT": "/untrusted", "DATABASE_URL": "private", "OPENAI_API_KEY": "private"}
        for root, socket in (("", ""), ("/opt/centaeris/local", ""), ("", "/run/centaeris-local/worker.sock")):
            with (self.subTest(root=root, socket=socket), patch.dict(worker.os.environ, ambient, clear=True),
                  patch.object(worker.settings, "WORKSPACE_LOCAL_ROOT", root),
                  patch.object(worker.settings, "WORKSPACE_LOCAL_SOCKET", socket),
                  patch.object(worker.asyncio, "create_subprocess_exec", return_value=process) as spawn,
                  patch.object(worker.Supervisor, "serve", new_callable=AsyncMock)):
                await worker.run("node", True)
                env = spawn.await_args.kwargs["env"]
                self.assertEqual(env.get("WORKSPACE_LOCAL_ROOT"), root or None)
                self.assertEqual(env.get("WORKSPACE_LOCAL_SOCKET"), socket or None)
                self.assertNotIn("DATABASE_URL", env)
                self.assertNotIn("OPENAI_API_KEY", env)

    async def test_parent_and_child_renew_while_ordinary_work_is_blocked(self):
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        waiting = asyncio.Event()
        release = Event()

        def wait_for_tool():
            loop.call_soon_threadsafe(waiting.set)
            release.wait(timeout=10)

        tool = asyncio.create_task(worker.database(wait_for_tool))
        await waiting.wait()
        supervisor = worker.Supervisor(None, tools=True)
        self.addCleanup(supervisor.renewals.shutdown)
        supervisor.send = AsyncMock()
        renewals = asyncio.Queue()

        def renew(lease):
            loop.call_soon_threadsafe(renewals.put_nowait, lease.token)

        tasks = [asyncio.create_task(supervisor.heartbeat(SimpleNamespace(token=token), renew))
                 for token in ("parent", "child")]
        try:
            async with asyncio.timeout(5):
                self.assertEqual({await renewals.get(), await renewals.get()}, {"parent", "child"})
            self.assertFalse(tool.done())
            supervisor.send.assert_not_awaited()
        finally:
            release.set()
            for task in tasks:
                task.cancel()
            await asyncio.gather(tool, *tasks, return_exceptions=True)

    async def test_lease_loss_during_retrieval_discards_the_late_result(self):
        lease = SimpleNamespace(token="held")
        inbox = asyncio.Queue()
        inbox.put_nowait({"op": "beginTool"})
        inbox.put_nowait({"op": "done", "ok": True})
        started = asyncio.Event()
        blocked = asyncio.Event()
        revoked = asyncio.Event()
        requests = []
        dispatch = Mock()

        async def send(job, **message):
            requests.append(message)
            if message["op"] == "abort":
                self.assertTrue(blocked.is_set())
                revoked.set()

        def renew(lease):
            raise worker.WorkspaceLeaseLost()

        async def database(operation, *args):
            if operation == dispatch.receive:
                blocked.set()
                await revoked.wait()
                return {"result": "private passage"}
            if operation == dispatch.start:
                return {"op": "run"}
            return operation(*args)

        supervisor = worker.Supervisor(None, tools=True)
        supervisor.send = send
        self.addCleanup(supervisor.renewals.shutdown)
        supervisor.inboxes["held"] = inbox
        with patch.multiple(worker, ChatDispatch=lambda _: dispatch, database=database, renew_workspace_run=renew):
            async with asyncio.timeout(6):
                await supervisor.execute(lease, inbox, started)
        self.assertEqual(requests, [{"op": "run"}, {"op": "abort"}, {"op": "reply", "ok": False}])
        dispatch.finish.assert_called_once_with(False)
        self.assertFalse(supervisor.inboxes)

    async def test_remote_discovery_releases_the_claim_loop_and_renews_before_send(self):
        lease = SimpleNamespace(token="remote")
        supervisor = worker.Supervisor(None, True)
        started = asyncio.Event()
        renewed = asyncio.Event()
        dispatch = Mock()
        inbox = asyncio.Queue()
        supervisor.inboxes[lease.token] = inbox
        inbox.put_nowait({"op": "done", "ok": True})

        async def heartbeat(active, renew):
            self.assertEqual(active, lease)
            renewed.set()
            await asyncio.Event().wait()

        async def database(operation, *args):
            if operation == dispatch.start:
                dispatch.on_discovery()
                await started.wait()
                await renewed.wait()
                return {"op": "run"}
            return operation(*args)

        async def send(job, **message):
            self.assertTrue(started.is_set())
            self.assertEqual(job, lease.token)

        supervisor.send = send
        supervisor.heartbeat = heartbeat
        with patch.multiple(worker, ChatDispatch=lambda _: dispatch, database=database):
            async with asyncio.timeout(3):
                await supervisor.execute(lease, inbox, started)
        dispatch.finish.assert_called_once_with(True)

    async def test_drain_pauses_claims_but_pending_responses_do_not(self):
        leases = [SimpleNamespace(token=str(i)) for i in range(33)]
        claimed = iter(leases)
        pipe_blocked = asyncio.Event()
        writable = asyncio.Event()
        all_sent = asyncio.Event()
        finished = asyncio.Event()
        requests = []
        results = {}

        async def drain():
            pipe_blocked.set()
            await writable.wait()
            if len(requests) == len(leases):
                all_sent.set()

        def dispatch(lease):
            def finish(success):
                results[lease.token] = success
                if len(results) == len(leases):
                    finished.set()

            return SimpleNamespace(start=lambda tools: {"op": "run"}, finish=finish)

        async def database(operation, *args):
            return operation(*args)

        source = asyncio.StreamReader()
        sink = SimpleNamespace(write=lambda data: requests.append(json.loads(data)["id"]), drain=drain)
        supervisor = worker.Supervisor(SimpleNamespace(stdin=sink, stdout=source), tools=False)
        claim = Mock(side_effect=lambda: next(claimed, None))
        with patch.multiple(worker, claim_workspace_run=claim, ChatDispatch=dispatch, database=database):
            task = asyncio.create_task(supervisor.serve())
            try:
                async with asyncio.timeout(5):
                    await pipe_blocked.wait()
                    self.assertEqual(claim.call_count, 1)
                    writable.set()
                    await all_sent.wait()
                    self.assertEqual(requests, [lease.token for lease in leases])
                    self.assertFalse(results)
                    for job in reversed(requests):
                        source.feed_data(json.dumps({"id": job, "op": "done", "ok": True}).encode() + b"\n")
                    await finished.wait()
                    self.assertEqual(results, dict.fromkeys(requests, True))
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
