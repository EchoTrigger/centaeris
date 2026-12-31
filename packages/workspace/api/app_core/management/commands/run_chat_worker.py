"""Supervise one persistent Agents SDK process. Only business operations cross the pipe."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import logging
import os
from pathlib import Path
import shutil

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connections

from app_core.chat_dispatch import ChatDispatch
from app_core.material_contract import KnowledgeError
from app_core.workspace_run_lease import WorkspaceLeaseLost, claim_workspace_run, renew_workspace_run


LOGGER = logging.getLogger(__name__)
WORKER = Path(__file__).resolve().parents[4] / "agent-worker" / "dist" / "index.js"


def _db(operation, *args):
    try:
        return operation(*args)
    finally:
        # Don't hold a pool slot across network waits. Outside a pool each executor
        # thread reuses its own socket, including while polling an idle queue.
        for connection in connections.all(initialized_only=True):
            if connection.settings_dict["OPTIONS"].get("pool") or connection.errors_occurred:
                connection.close()


async def database(operation, *args):
    return await asyncio.to_thread(_db, operation, *args)


def _renew(renew, lease):
    # A renewal thread may be the last to use its own unpooled connection.
    try:
        renew(lease)
    finally:
        connections.close_all()


class Supervisor:
    def __init__(self, process, tools):
        self.process = process
        self.tools = tools
        self.inboxes = {}
        # MCP and tool waits can occupy every thread of the ordinary executor.
        self.renewals = ThreadPoolExecutor(thread_name_prefix="chat-renewal")

    async def send(self, job, **message):
        data = json.dumps({"id": job, **message}, ensure_ascii=False, allow_nan=False)
        self.process.stdin.write(data.encode() + b"\n")
        await self.process.stdin.drain()

    async def read(self):
        while line := await self.process.stdout.readline():
            message = json.loads(line)
            inbox = self.inboxes.get(message.pop("id"))
            if inbox is not None:
                inbox.put_nowait(message)
        raise CommandError("Chat worker disconnected")

    async def heartbeat(self, lease, renew=renew_workspace_run):
        while True:
            await asyncio.sleep(2)
            try:
                await asyncio.get_running_loop().run_in_executor(self.renewals, _renew, renew, lease)
            except Exception as error:
                if not isinstance(error, WorkspaceLeaseLost):
                    LOGGER.warning("Chat renewal failed (%s)", type(error).__name__)
                await self.send(str(lease.token), op="abort")
                return

    async def execute(self, lease, inbox, started, dispatch=None):
        job = str(lease.token)
        renew = renew_workspace_run if dispatch is None else dispatch.renew
        if dispatch is None:
            dispatch = ChatDispatch(lease)
            if self.tools:
                # Discovery may wait for a remote MCP server. Release the claim
                # loop at that point, keeping stdin drain as normal backpressure.
                loop = asyncio.get_running_loop()
                dispatch.on_discovery = lambda: loop.call_soon_threadsafe(started.set)
        success = None
        aborted = False
        heartbeat = None
        try:
            heartbeat = asyncio.create_task(self.heartbeat(lease, renew))
            request = await database(dispatch.start, self.tools)
            if heartbeat.done():
                heartbeat.result()
                return
            await self.send(job, **request)
            started.set()
            while True:
                message = await inbox.get()
                if heartbeat.done():
                    heartbeat.result()
                    aborted = True
                if message.get("op") == "done":
                    success = not aborted and message == {"op": "done", "ok": True}
                    break
                try:
                    if aborted and message.get("op") != "settle":
                        raise WorkspaceLeaseLost()
                    reply = await database(dispatch.receive, message)
                except Exception as exc:
                    # Never forward DB errors, prompt fragments or provider secrets.
                    code = exc.code if isinstance(exc, KnowledgeError) else type(exc).__name__
                    LOGGER.warning("Chat operation denied (%s)", code)
                    aborted = True
                    await self.send(job, op="reply", ok=False)
                else:
                    if heartbeat.done() and message.get("op") != "settle":
                        await self.send(job, op="reply", ok=False)
                    else:
                        await self.send(job, op="reply", ok=True, **reply)
        except (BrokenPipeError, ConnectionResetError):
            # Leave the lease to expire. A replacement can resume a committed turn.
            raise
        except Exception as exc:
            LOGGER.warning("Chat worker interrupted (%s)", type(exc).__name__)
            success = False
        finally:
            started.set()
            if heartbeat is not None:
                heartbeat.cancel()
                await asyncio.gather(heartbeat, return_exceptions=True)
            self.inboxes.pop(job)
            try:
                if success is not None:
                    await database(dispatch.finish, success)
            except WorkspaceLeaseLost:
                pass

    async def serve(self):
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(self.read())
            if self.tools:
                from app_core.chat_children import serve_children
                tasks.create_task(serve_children(self))
            while True:
                lease = await database(claim_workspace_run)
                if not lease:
                    await asyncio.sleep(0.05)
                    continue
                inbox = asyncio.Queue(maxsize=2)
                self.inboxes[str(lease.token)] = inbox
                # Finish local preparation and drain the pipe before claiming
                # again. Provider responses can remain in flight independently.
                started = asyncio.Event()
                tasks.create_task(self.execute(lease, inbox, started))
                await started.wait()


async def run(node, tools):
    env = {k: v for k, v in os.environ.items() if k.upper() in {
        "PATH", "SYSTEMROOT", "NODE_EXTRA_CA_CERTS", "SSL_CERT_FILE",
    }}
    if settings.WORKSPACE_LOCAL_ROOT:
        env["WORKSPACE_LOCAL_ROOT"] = settings.WORKSPACE_LOCAL_ROOT
    if settings.WORKSPACE_LOCAL_SOCKET:
        env["WORKSPACE_LOCAL_SOCKET"] = settings.WORKSPACE_LOCAL_SOCKET
    env.update(OPENAI_AGENTS_DONT_LOG_MODEL_DATA="1", OPENAI_AGENTS_DONT_LOG_TOOL_DATA="1")
    process = await asyncio.create_subprocess_exec(
        node, str(WORKER), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, env=env, limit=4 * 1024 * 1024,
    )
    try:
        supervisor = Supervisor(process, tools)
        with supervisor.renewals:
            await supervisor.serve()
    finally:
        if process.returncode is None:
            process.kill()
        await process.wait()


class Command(BaseCommand):
    help = "Process Web chat runs with the local TypeScript worker."

    def add_arguments(self, parser):
        parser.add_argument("--no-tools", action="store_true")

    def handle(self, *, no_tools, **options):
        node = shutil.which("node")
        if not node or not WORKER.is_file():
            raise CommandError("Install Node and build @centaeris/agent-worker")
        asyncio.run(run(node, not no_tools))
