"""Opt-in live model acceptance, inside the isolated MCP E2E API container.

Input is one stdin JSON object containing a temporary secret. Never log it.
Use the Workspace upload and message APIs, chat worker and material processor.
Verify the browser's run and transcript citation projections after completion.
"""
import json
import os
from pathlib import Path
import sys
import time
import uuid


def cited_sources(snapshot, transcript, session_id, run_id, calls):
    """Accept only answer references backed by the same run, tool result and browser source."""
    if (snapshot.get("schema") != "workspace.citations.v3" or snapshot.get("agentRunId") != run_id
            or snapshot.get("sessionId") != session_id or transcript.get("sessionId") != session_id):
        return set()
    answer = snapshot.get("answer") or {}
    references = answer.get("references", [])
    matched = set()
    for binding in transcript.get("bindings", []):
        source = binding.get("snapshot", {})
        call_id = binding.get("sourceToolCallId")
        selected = source.get("answer") or {}
        if (not call_id or calls.get(binding.get("sourceSequence")) != call_id
                or source.get("agentRunId") != run_id or source.get("sessionId") != session_id
                or source.get("schema") != snapshot["schema"]
                or not answer.get("sourceSequence") or selected.get("sourceSequence") != answer["sourceSequence"]):
            continue
        for citation in source.get("citations", []):
            identity = citation.get("citationId")
            if (identity and citation in snapshot.get("citations", [])
                    and citation.get("sourceToolCallId") == call_id
                    and citation.get("sourceUrl") == f"/api/citations/{identity}"
                    and any(ref.get("citationId") == identity and ref.get("ref") and ref in references
                            for ref in selected.get("references", []))):
                matched.add(identity)
    return matched


def browser_citations(browser, run):
    calls = {str(sequence): call for sequence, call in run.events.filter(
        payload__type="tool_result", payload__payload__resultState="successWithOutput",
        payload__payload__toolName__in=["search_materials", "read_material"],
    ).values_list("sequence", "payload__payload__callId")}
    if not calls:
        return set()
    base = f"/api/sessions/{run.session_id}"
    snapshot = browser.get(f"{base}/agent-runs/{run.pk}/citations")
    transcript = browser.get(f"{base}/transcript/citations", {"sequence": list(calls)})
    if snapshot.status_code != 200 or transcript.status_code != 200:
        return set()
    return cited_sources(snapshot.json(), transcript.json(), run.session_id, run.pk, calls)


def verify_persistence(run_id, *, revoke=False):
    """No paid calls; rerun after restarting the isolated services."""
    if os.environ.get("MCP_E2E_ISOLATED") != "1":
        raise RuntimeError("Requires isolated acceptance deployment")
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "packages/workspace/api"))
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "api.settings")
    import django
    django.setup()
    from django.test import Client
    from app_core.models import AgentRun, SessionCitationProjection, MaterialEvidenceReceipt, ProviderCredential, DerivedRepresentation
    from app_core.session_event import rebuild_agent_run_citation_projection
    from app_core.material_contract import sha256_bytes
    from app_core.tests import streaming_response_bytes

    run = AgentRun.objects.get(pk=run_id, user__username__startswith="mcp-live-",
                               workspace__name="Isolated material acceptance", allocation_state="neverAllocated")
    if run.modelConfig.provider.workspace_id != run.workspace_id or run.workspace.createdBy_id != run.user_id:
        raise RuntimeError("Unexpected acceptance workspace or provider scope")
    before = set(SessionCitationProjection.objects.filter(agent_run=run).values_list("citationId", flat=True))
    after = rebuild_agent_run_citation_projection(run)
    browser = Client(HTTP_HOST="localhost")
    browser.force_login(run.user)
    previews = []
    for citation in after:
        response = browser.get(f"/api/citations/{citation.citationId}/preview")
        representation = DerivedRepresentation.objects.get(pk=citation.representationId)
        expected_hash = representation.previewPdfSha256 or representation.canonicalTextSha256
        previews.append(response.status_code == 200 and sha256_bytes(streaming_response_bytes(response)) == expected_hash)
    cited = browser_citations(browser, run)
    checks = {"completed": run.status == "completed", "stableCitationIds": bool(before) and before == {c.citationId for c in after},
        "receiptPersisted": MaterialEvidenceReceipt.objects.filter(call__agent_run=run).exists(),
        "previewMatches": bool(previews) and all(previews),
        "temporaryCredentialRemoved": not ProviderCredential.objects.filter(provider_id=run.modelConfig.provider_id).exists(),
        "historyExposesCitation": any(c.citationId in cited for c in after)}
    print(json.dumps({"stage": "persistence", "runId": run.id, "checks": checks}), flush=True)
    if revoke:
        from app_core.models import WorkspaceMembership
        WorkspaceMembership.objects.filter(workspace=run.workspace, user=run.user).delete()
        snapshot = browser.get(f"/api/sessions/{run.session_id}/agent-runs/{run.id}/citations")
        denied = snapshot.status_code == 404 and all(
            browser.get(f"/api/citations/{citation.citationId}/preview").status_code == 404
            for citation in after)
        print(json.dumps({"stage": "revocation", "snapshotAndPreviewsDenied": denied}), flush=True)
        checks["revocationDenied"] = denied
    return all(checks.values())


def main():
    if os.environ.get("MCP_E2E_ISOLATED") != "1":
        raise RuntimeError("Requires isolated acceptance deployment")
    configuration = json.loads(sys.stdin.readline())
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "packages/workspace/api"))
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "api.settings")
    import django
    django.setup()
    from django.contrib.auth.models import User
    from django.core.files.uploadedfile import SimpleUploadedFile
    from django.test import Client
    from app_core.models import (Workspace, WorkspaceMembership, ModelConfig, ModelProvider,
        ProviderCredential, AgentRun, SessionAssetLink,
        MaterialProcessingTask, DerivedRepresentation, MaterialEvidenceReceipt,
        SessionCitationProjection, SessionEvent, ModelRunLog)
    from app_core.answer_citations import answer_refs
    from app_core.credentials import encrypt_credential_secret
    from app_core.material_contract import sha256_bytes

    user = User.objects.create_user(username="mcp-live-" + uuid.uuid4().hex)
    workspace = Workspace.objects.create(name="Isolated material acceptance", createdBy=user)
    WorkspaceMembership.objects.create(workspace=workspace, user=user, role="owner")
    provider = ModelProvider.objects.create(workspace=workspace, displayName="Isolated DeepSeek", api="openai-completions",
                                           apiBase="https://api.deepseek.com")
    credential = ProviderCredential.objects.create(provider=provider, displayName="Temporary",
        encryptedSecret=encrypt_credential_secret(configuration.pop("secret")), createdBy=user, updatedBy=user)
    run = None
    try:
        browser = Client(HTTP_HOST="localhost")
        browser.force_login(user)
        model = ModelConfig.objects.create(provider=provider, modelName="deepseek-v4-flash",
            displayName="Live material probe", resolvedApi=provider.api, resolvedApiBase=provider.apiBase,
            contextTokens=131072, maxOutputTokens=2048)
        nonce = uuid.uuid4().hex
        content = f"The acceptance code is {nonce}.\n".encode()
        sessions = f"/api/workspaces/{workspace.pk}/sessions"
        created = browser.post(sessions, data={"operationId": uuid.uuid4().hex}, content_type="application/json")
        if created.status_code != 201:
            raise RuntimeError(f"Session creation failed: {created.status_code}")
        session_id = created.json()["sessionId"]
        uploaded = browser.post(f"/api/sessions/{session_id}/uploads", {
            "files": SimpleUploadedFile("acceptance.txt", content, content_type="text/plain"),
        })
        if uploaded.status_code != 201:
            raise RuntimeError(f"Material upload failed: {uploaded.status_code}")
        link = SessionAssetLink.objects.get(pk=uploaded.json()["assets"][0]["id"],
                                            session_id=session_id, workspace=workspace, attachedBy=user)
        item = link.userLibraryObject
        if item.sha256 != sha256_bytes(content):
            raise RuntimeError("Uploaded material identity mismatch")
        response = browser.post(f"{sessions}/{session_id}/messages",
            data=json.dumps({"operationId": uuid.uuid4().hex,
                "text": "Use search_materials with query 'acceptance code' and scope 'attached'. "
                "Continue with processing_cursor from preparation.nextCursor if needed. "
                "Use read_material on the matching hit and report the code with its [[cite:S...]] reference.",
                "attachmentRefs": [link.id], "modelConfigRef": model.id}), content_type="application/json")
        if response.status_code != 202:
            raise RuntimeError(f"Message admission failed: {response.status_code}")
        run = AgentRun.objects.get(pk=response.json()["agentRunId"], session_id=session_id, workspace=workspace, user=user)
        print(json.dumps({"stage": "admitted", "runId": run.id}), flush=True)
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            run.refresh_from_db()
            if run.status in {"completed", "failed", "cancelled", "interrupted"}:
                break
            if ModelRunLog.objects.filter(agentRunId=run.id).count() >= 6:
                raise RuntimeError("Model request budget reached")
            time.sleep(1)
        records = list(SessionEvent.objects.filter(agent_run=run).order_by("sequence"))
        events = [r.payload for r in records]
        receipts = list(MaterialEvidenceReceipt.objects.filter(call__agent_run=run))
        citations = list(SessionCitationProjection.objects.filter(agent_run=run))
        cited = browser_citations(browser, run)
        final = next((r for r in reversed(records) if r.projects_to_agent_run_stream
                      and r.payload["type"] == "assistant_message"), None)
        selected = set(answer_refs(final))
        answer = final.payload["payload"]["modelMarkdown"] if final and final.payload["payload"].get("status") == "done" else ""
        checks = {"completed": run.status == "completed", "receiptPersisted": bool(receipts),
            "realProcessingCompleted": MaterialProcessingTask.objects.filter(payload__inputIdentity__ownerId=item.pk, executionBackend="platform", status="completed", attemptCount__gte=1).exists(),
            "citationProjected": bool(citations), "answerContainsUnknownCode": nonce in answer,
            "answerReferencesCitation": any(c.citationId in cited and c.citationRef in selected for c in citations),
            "historyExposesCitation": any(c.citationId in cited for c in citations),
            "hasToolSuccess": {"search_materials", "read_material"} <= {e["payload"]["toolName"] for e in events
                if e["type"] == "tool_result" and e["payload"]["resultState"] == "successWithOutput"}}
        previews = []
        for citation in citations:
            preview = browser.get(f"/api/citations/{citation.citationId}/preview")
            if preview.status_code == 200:
                from app_core.tests import streaming_response_bytes
                representation = DerivedRepresentation.objects.get(pk=citation.representationId)
                expected_hash = representation.previewPdfSha256 or representation.canonicalTextSha256
                previews.append(sha256_bytes(streaming_response_bytes(preview)) == expected_hash)
            else:
                previews.append(False)
        checks["previewMatches"] = bool(previews) and all(previews)
        print(json.dumps({"stage": "result", "status": run.status, "checks": checks,
            "events": [{"type": e.get("type"), "tool": e.get("payload", {}).get("toolName")} for e in events],
            "usage": list(ModelRunLog.objects.filter(agentRunId=run.id).values("status", "promptTokens", "completionTokens", "totalTokens"))}), flush=True)
        if not all(checks.values()):
            raise RuntimeError("Live material acceptance failed")
    finally:
        # Stop further paid calls even if admission, execution or assertions fail.
        ModelProvider.objects.filter(pk=provider.pk).update(enabled=False)
        credential.delete()
        if run is not None:
            run.refresh_from_db()
            if run.status not in {"completed", "failed", "cancelled", "interrupted"}:
                browser.post(f"/api/sessions/{session_id}/agent-runs/{run.id}/cancel", data={}, content_type="application/json")


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--verify-revocation":
        raise SystemExit(0 if verify_persistence(sys.argv[2], revoke=True) else 1)
    if len(sys.argv) == 3 and sys.argv[1] == "--verify":
        raise SystemExit(0 if verify_persistence(sys.argv[2]) else 1)
    if len(sys.argv) != 1:
        raise SystemExit("Use stdin for a live run, or --verify RUN_ID without a credential")
    main()
