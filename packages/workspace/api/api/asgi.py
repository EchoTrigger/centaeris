import os
from contextlib import AsyncExitStack
import django
from asgiref.sync import sync_to_async
from django.db import connection


os.environ.setdefault("DJANGO_SETTINGS_MODULE", "api.settings")

django.setup(set_prefix=False)

from app_core.api_memory import ApiMemoryObservations, mark_response_stream
from app_core.platform_mcp import create_mcp_app
from app_core.presentation_service import create_presentation_hub
from app_core.workspace_transcript import stream_transcript_content
from app_core.upload_ingress import ManagedUploadASGIHandler, StorageIngressApplication


@sync_to_async(thread_sensitive=True)
def release_stream_connection():
    # SessionMiddleware can acquire a fresh lease after the view returns.
    # Release it on its ORM thread before waiting on storage or a slow reader.
    if not connection.in_atomic_block:
        connection.close()


class ObservedUploadASGIHandler(ManagedUploadASGIHandler):
    async def send_response(self, response, send):
        if response.streaming:
            mark_response_stream()
            await release_stream_connection()
        return await super().send_response(response, send)


django_application = ObservedUploadASGIHandler()


class WorkspaceApplication:
    def __init__(self):
        self.mcp = create_mcp_app()
        self.presentation_hub = create_presentation_hub()
        self.memory_observations = ApiMemoryObservations()
        self.http_application = StorageIngressApplication(self._serve_http)

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            async with AsyncExitStack() as resources:
                resources.push_async_callback(self.presentation_hub.aclose)
                resources.push_async_callback(self.memory_observations.aclose)
                async def owned_receive():
                    message = await receive()
                    if message["type"] == "lifespan.shutdown":
                        await resources.aclose()
                    return message
                async def owned_send(message):
                    if message["type"] == "lifespan.startup.complete":
                        self.memory_observations.start()
                    await send(message)
                return await self.mcp(scope, owned_receive, owned_send)
        if scope["type"] == "http":
            return await self.memory_observations.observe_http(scope, receive, send, self.http_application)
        return await self._serve_http(scope, receive, send)

    async def _serve_http(self, scope, receive, send):
        owned_scope = {**scope, "centaeris.presentationHub": self.presentation_hub,
                       "centaeris.transcriptContentReader": stream_transcript_content}
        if scope.get("path") == "/internal/mcp":
            return await self.mcp(owned_scope, receive, send)
        return await django_application(owned_scope, receive, send)


application = WorkspaceApplication()
