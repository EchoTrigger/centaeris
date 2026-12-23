"""Real Rust ToolLayer -> MCP HTTP -> Django receipts interoperability gate.

Owns a random test database and a loopback listener. Seeds a processed material;
does not claim Docker processor, model loop, or lease-recovery acceptance.
"""

import argparse
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections import Counter


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--shared-source", action="store_true",
                        help="Search a group-granted Source without attaching any file.")
    parser.add_argument("--runtime-test-executable", type=Path,
                        help="Use the runtime_server test binary built from this source tree.")
    arguments = parser.parse_args()
    root = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(root / "packages/workspace/api"))
    with tempfile.TemporaryDirectory(prefix="platform-mcp-client-") as storage:
        os.environ.update(DJANGO_SETTINGS_MODULE="api.test_settings", STORAGE_ROOT=storage,
                          RUNTIME_URL="http://127.0.0.1:1", REDIS_URL="redis://127.0.0.1:1/15")
        import django
        django.setup()
        import uvicorn
        from django.conf import settings
        from django.contrib.auth.models import User
        from django.core.files.base import ContentFile
        from django.core.files.storage import default_storage
        from django.db import connections, transaction
        from django.test import Client
        from django.test.runner import DiscoverRunner
        from api.asgi import WorkspaceApplication
        from app_core.models import (Workspace, WorkspaceMembership, ModelConfig, AgentRun, UserLibraryObject,
                                     SessionAssetLink, DerivedRepresentation, ProcessingSpecification, MaterialEvidenceReceipt,
                                     Source, SourceGrant, SourceObject, WorkspaceGroup)
        from app_core.testing import create_session
        from app_core.assets import captured_input_fields
        from app_core.agent_run_authorization_factory import create_agent_run_authorization
        from app_core.material_contract import sha256_bytes
        from app_core.material_identity import processing_spec_digest, representation_id
        from app_core.test_platform_mcp import processing_specification
        from app_core.session_event import rebuild_agent_run_citation_projection

        settings.DATABASES["default"]["TEST"]["NAME"] = "test_platform_mcp_" + uuid.uuid4().hex[:12]
        runner = DiscoverRunner(interactive=False, verbosity=0)
        databases = runner.setup_databases()
        server = thread = listener = None
        try:
            user = User.objects.create_user(username="material-client")
            owner = User.objects.create_user(username="material-owner") if arguments.shared_source else user
            workspace = Workspace.objects.create(name="Client test", createdBy=owner)
            WorkspaceMembership.objects.create(workspace=workspace, user=owner, role="owner")
            if arguments.shared_source:
                WorkspaceMembership.objects.create(workspace=workspace, user=user, role="member")
            session = create_session(workspace=workspace, owner=user)
            model = ModelConfig.objects.create(id="material-model", displayName="Test")
            content = (("资料证据编号 A731. Real Rust client material evidence 界😀. " * 6000) + "\n").encode("utf-8")
            key = default_storage.save("test/material.md", ContentFile(content))
            run = AgentRun.objects.create(workspace=workspace, session=session, user=user, modelConfig=model, prompt="Find material")
            specification = processing_specification()
            digest = processing_spec_digest(specification)
            spec = ProcessingSpecification.objects.create(specDigest=digest, payload=specification)
            metadata = {"displayName": "Material.md", "contentType": "text/markdown", "sizeBytes": len(content),
                        "sha256": sha256_bytes(content), "storageKey": key, "contentGeneration": 1, "status": "ready"}
            grant = pending = None
            if arguments.shared_source:
                source = Source.objects.create(workspace=workspace, sourceType="uploadedFile", name="Team procedures",
                                               status="ready", createdBy=owner)
                group = WorkspaceGroup.objects.create(workspace=workspace, kind="all_members",
                                                       name="Everyone", createdBy=owner)
                grant = SourceGrant.objects.create(workspace=workspace, source=source, workspaceGroup=group,
                                                   accessLevel="read", createdBy=owner)
                item = SourceObject.objects.create(workspace=workspace, source=source, objectType="file",
                                                   displayPath="Material.md", sourceVersion="original-1", **metadata)
                pending = SourceObject.objects.create(workspace=workspace, source=source, objectType="file",
                    displayPath="Pending.md", sourceVersion="original-1",
                    **{**metadata, "displayName": "Pending.md"})
                authorization = create_agent_run_authorization(run, image_digest="sha256:" + "a" * 64,
                                                               shared_source_ids=[source.id])
                assert authorization.payload["assetRefs"] == []
                identity = {"ownerKind": "sourceObject", "ownerId": item.id, "generation": 1, "sha256": item.sha256}
                link = None
            else:
                item = UserLibraryObject.objects.create(owner=user, objectKind="file", **metadata)
                link = SessionAssetLink.objects.create(workspace=workspace, session=session, userLibraryObject=item,
                    attachedBy=user, capturedDisplayName=item.displayName, capturedContentType=item.contentType,
                    **captured_input_fields(item))
                authorization = create_agent_run_authorization(run, [link.id], image_digest="sha256:" + "a" * 64)
                identity = authorization.payload["assetRefs"][0]["inputIdentity"]

            def store_representation(identity, content, key):
                from app_core.material_block_index import index_verified_text
                from app_core.material_search_index import mark_search_chunks_published, store_search_segments
                from app_core.material_segments import build_search_segments

                manifest = {"pages": [{"pageText": {"page": 1, "route": "nativeText", "text": content.decode("utf-8")},
                    "canonicalStartLine": 1, "canonicalEndLine": 1 + content.count(b"\n"),
                    "canonicalStartByte": 0, "canonicalEndByte": len(content)}]}
                with transaction.atomic():
                    representation = DerivedRepresentation.objects.create(representationId=representation_id(identity, digest),
                        ownerKind=identity["ownerKind"], ownerId=identity["ownerId"],
                        ownerContentGeneration=identity["generation"], ownerSha256=identity["sha256"],
                        processingSpecification=spec, pageCount=1, canonicalTextKey=key, canonicalTextSizeBytes=len(content),
                        canonicalTextSha256=sha256_bytes(content), manifest=manifest)
                    index_verified_text(representation, content)
                    store_search_segments(
                        representation, build_search_segments(representation.pk, manifest, content),
                    )
                    mark_search_chunks_published(representation.pk)

            store_representation(identity, content, key)
            requests = []
            methods = []
            call_ids = []
            rejected_input_seen = False
            application = WorkspaceApplication()

            async def counted(scope, receive, send):
                nonlocal rejected_input_seen
                if scope["type"] != "http":
                    return await application(scope, receive, send)
                path = scope["path"]
                requests.append(path)
                body = bytearray()

                async def observe_request():
                    nonlocal rejected_input_seen
                    message = await receive()
                    if path == "/internal/mcp" and scope["method"] == "POST" and message["type"] == "http.request":
                        body.extend(message.get("body", b""))
                        if not message.get("more_body"):
                            payload = json.loads(body)
                            methods.append(payload["method"])
                            if payload["method"] == "tools/call":
                                headers = dict(scope["headers"])
                                call_id = headers.get(b"x-workspace-tool-call-id")
                                if call_id is not None:
                                    call_ids.append(call_id.decode("ascii"))
                                if payload["params"]["arguments"].get("input_ref") == "not-authorized":
                                    rejected_input_seen = True
                    return message

                async def observe_response(message):
                    if path == "/internal/mcp/credential" and rejected_input_seen and message["type"] == "http.response.start":
                        from app_core.material_tool_catalog import MATERIAL_TOOL_CATALOG_HEADER
                        header = MATERIAL_TOOL_CATALOG_HEADER.lower().encode("ascii")
                        original = message["headers"]
                        assert any(key.lower() == header for key, _ in original)
                        message = {**message, "headers": [
                            (key, b"sha256:" + b"0" * 64 if key.lower() == header else value)
                            for key, value in original
                        ]}
                    await send(message)

                await application(scope, observe_request, observe_response)

            listener = socket.socket()
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            address = f"http://127.0.0.1:{listener.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(counted, log_level="error", lifespan="on"))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
            thread.start()
            deadline = time.monotonic() + 10
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(0.02)
            if not server.started:
                raise RuntimeError("test API failed to start")
            database = settings.DATABASES["default"]
            fixture = {"apiUrl": address, "token": settings.INTERNAL_API_TOKEN, "runId": run.id,
                "sessionId": session.id, "workspaceId": workspace.id, "turnId": run.turn_id,
                "authorizationDigest": authorization.digest, "specification": specification,
                "specDigest": digest, "inputRef": link.id if link else None, "expectedTextSha256": sha256_bytes(content),
                "sharedSource": arguments.shared_source,
                "database": {key: database[key] for key in ("HOST", "PORT", "NAME", "USER", "PASSWORD")}}
            environment = {**os.environ, "PLATFORM_MCP_CLIENT_FIXTURE": json.dumps(fixture)}
            fixture_name = "platform_materials::tests::python_http_interoperability"
            test_args = ["--ignored", "--exact", "--nocapture"]
            command = ([str(arguments.runtime_test_executable.resolve()), fixture_name, *test_args]
                       if arguments.runtime_test_executable else
                       ["cargo", "test", "--locked", "-p", "runtime_server", fixture_name, "--", *test_args])
            subprocess.run(command, cwd=root, env=environment, check=True, timeout=180)
            count = MaterialEvidenceReceipt.objects.count()
            assert requests.count("/internal/mcp/credential") == count + 3, requests
            method_counts = Counter(methods)
            assert method_counts["server/discover"] + method_counts["initialize"] == 1, method_counts
            assert method_counts["tools/list"] == 1, method_counts
            assert method_counts["tools/call"] == count + 1, method_counts
            assert call_ids == [f"material-client-{index}" for index in range(count + 1)], call_ids
            assert count > 1
            projected = rebuild_agent_run_citation_projection(run)
            assert len(projected) == count
            assert len(rebuild_agent_run_citation_projection(run)) == count
            browser = Client(HTTP_HOST="localhost")
            browser.force_login(user)
            snapshot_response = browser.get(f"/api/sessions/{session.id}/agent-runs/{run.id}/citations")
            assert snapshot_response.status_code == 200
            snapshot = snapshot_response.json()
            assert len(snapshot["citations"]) == count
            # Cross-language parity: the real Python response must pass the web validator.
            subprocess.run(["node", "--input-type=module", "-e",
                "import {readFileSync} from 'node:fs'; import {validateCitationSnapshot} from './packages/workspace/web/src/chat/citationSnapshot.ts'; "
                "const s=JSON.parse(readFileSync(0,'utf8')); validateCitationSnapshot(s,s.sessionId,s.agentRunId);"],
                cwd=root, input=json.dumps(snapshot), text=True, check=True, timeout=30)
            preview = browser.get(f"/api/citations/{projected[0].citationId}/preview")
            assert preview.status_code == 200, (preview.status_code, preview.content)
            from asgiref.sync import async_to_sync

            async def preview_bytes():
                return b"".join([chunk async for chunk in preview.streaming_content])

            try:
                assert async_to_sync(preview_bytes)() == content
            finally:
                preview.close()
            if arguments.shared_source:
                verify_shared_source(address, run, authorization.digest, digest, specification, item, pending, grant,
                                     projected, browser, store_representation, key, content)
            print(f"Platform MCP client gate: {dict(method_counts)}, fresh credentials, catalog drift rejection, durable receipts and preview passed")
        finally:
            if server is not None:
                server.should_exit = True
            if thread is not None:
                thread.join(timeout=10)
            if listener is not None:
                listener.close()
            connections.close_all()
            runner.teardown_databases(databases)


def verify_shared_source(address, run, authorization_digest, spec_digest, specification, item, pending, grant,
                         citations, browser, store_representation, key, content):
    import httpx
    from django.core.files.base import ContentFile
    from django.core.files.storage import default_storage
    from app_core.agent_run_authorization_factory import create_agent_run_authorization
    from app_core.material_access import MaterialAccessContext
    from app_core.material_contract import sha256_bytes
    from app_core.models import AgentRun, MaterialOperation, SourceObject, Workspace, WorkspaceMembership
    from app_core.platform_mcp_auth import issue_credential
    from app_core.testing import create_session

    tools = {citation.sourceToolName: citation for citation in citations}
    assert {"search_materials", "read_material"} <= tools.keys()
    assert all(c.ownerKind == "sourceObject" and c.ownerRef == item.id for c in citations)
    first = tools["search_materials"]
    context = MaterialAccessContext(run.id, authorization_digest, specification, spec_digest)
    token = issue_credential(context)["accessToken"]
    operation = MaterialOperation.objects.get(agent_run=run, task__payload__inputIdentity__ownerId=pending.id)

    with httpx.Client(base_url=address, headers={"Authorization": f"Bearer {token}",
          "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-11-25"}) as client:
        def call(name, *, credential=token, **arguments):
            response = client.post("/internal/mcp", headers={"Authorization": f"Bearer {credential}"},
                                   json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                         "params": {"name": name, "arguments": arguments}})
            response.raise_for_status()
            return response.json()["result"]

        def assert_tool_error(result, code):
            assert result.get("isError") is True, result
            assert [item["text"] for item in result["content"]] == [code], result

        other = Workspace.objects.create(name="Independent workspace", createdBy=run.user)
        WorkspaceMembership.objects.create(workspace=other, user=run.user, role="owner")
        other_run = AgentRun.objects.create(workspace=other, session=create_session(workspace=other, owner=run.user),
                                          user=run.user, modelConfig=run.modelConfig, prompt="Find shared material")
        other_auth = create_agent_run_authorization(other_run, image_digest="sha256:" + "a" * 64)
        other_context = MaterialAccessContext(other_run.pk, other_auth.digest, specification, spec_digest)
        other_token = issue_credential(other_context)["accessToken"]
        isolated = call("search_materials", credential=other_token, query="A731")["structuredContent"]
        assert isolated["status"] == "not_searchable" and isolated["hits"] == []
        assert isolated["coverage"]["totalMaterials"] == 0
        assert_tool_error(call("read_material", credential=other_token, input_ref=first.inputRef),
                          "asset_unavailable")

        assert call("get_operation", operation_id=operation.pk)["structuredContent"]["status"] in {"pending", "queued"}
        no_hits = "Z092nevermatch"
        initial = call("search_materials", query=no_hits)["structuredContent"]
        assert initial["status"] == "no_hits" and initial["hits"] == []
        assert initial["coverage"]["unprocessedMaterials"] == 1 and not initial["coverage"]["complete"]

        store_representation({"ownerKind": "sourceObject", "ownerId": pending.id, "generation": 1,
                              "sha256": pending.sha256}, content, key)
        complete = call("search_materials", query=no_hits)["structuredContent"]
        assert complete["status"] == "no_hits" and complete["hits"] == [] and complete["coverage"]["complete"]

        changed = "资料新版编号 B214。\n".encode("utf-8")
        updated_key = default_storage.save("test/updated-material.md", ContentFile(changed))
        current_sha = sha256_bytes(changed)
        SourceObject.objects.filter(pk=item.pk).update(contentGeneration=2, sourceVersion="original-2",
                                                      storageKey=updated_key, sizeBytes=len(changed), sha256=current_sha)
        stale = call("read_material", input_ref=first.inputRef, representation_id=first.representationId)
        assert_tool_error(stale, "stale_generation")
        assert browser.get(f"/api/citations/{first.citationId}/preview").status_code == 409
        after_edit = call("search_materials", query="B214")["structuredContent"]
        assert after_edit["hits"] == [] and not after_edit["coverage"]["complete"]
        store_representation({"ownerKind": "sourceObject", "ownerId": item.id, "generation": 2,
                              "sha256": current_sha}, changed, updated_key)
        new_hits = call("search_materials", query="B214")["structuredContent"]
        updated = new_hits["hits"][0]
        assert updated["ownerGeneration"] == 2 and updated["ownerSha256"] == current_sha
        assert updated["inputRef"] != first.inputRef and updated["content"] == changed.decode("utf-8")

        grant.delete()
        denied = call("read_material", **updated["readMaterial"])
        assert_tool_error(denied, "asset_unavailable")
        assert browser.get(f"/api/citations/{first.citationId}/preview").status_code == 404
        after_revoke = call("search_materials", query="B214")["structuredContent"]
        assert after_revoke["hits"] == [] and after_revoke["coverage"]["totalMaterials"] == 0

    print("Shared Source gate: workspace isolation, indexed and pending coverage, complete miss, version change, and revocation passed")


if __name__ == "__main__":
    main()
