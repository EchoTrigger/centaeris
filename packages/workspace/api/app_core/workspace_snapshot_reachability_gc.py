"""Inspect archived recovery references without authorizing any deletion."""

from .models import AgentRunAuthorization, SessionWorkspacePreservation, WorkspaceSnapshotMigration
from .runtime_contract import WORKSPACE_ADMISSION_SCHEMA, validate_session_workspace
from .workspace_snapshot_publication import live_upload_keys
from .workspace_snapshot_roots import WorkspaceRootsUnavailable


def _descriptor_key(session, descriptor):
    validate_session_workspace(descriptor)
    if not descriptor["snapshotSizeBytes"]:
        return None
    return (f"workspaces/{session.workspace_id}/sessions/{session.pk}/snapshots/{descriptor['generation']}/"
            f"{descriptor['snapshotSha256'][7:]}.snapshot")


def _api_roots(session, manifest, key):
    roots = {root["objectRef"] for root in manifest["roots"]}
    if session.workspaceStorageKey:
        roots.add(session.workspaceStorageKey)
    ids = manifest["protectedAgentRunIds"]
    grants = AgentRunAuthorization.objects.filter(agent_run__session=session, agent_run_id__in=ids)
    for grant in grants:
        descriptor = grant.payload["sessionWorkspace"]
        if descriptor is None and grant.payload["schema"] == WORKSPACE_ADMISSION_SCHEMA:
            raise WorkspaceRootsUnavailable("workspace_snapshot_baseline_unknown")
        frozen_key = _descriptor_key(session, descriptor)
        if frozen_key:
            roots.add(frozen_key)
    # Physical leases are no longer available to disprove a preservation
    # receipt or an unregistered object's ownership. Keep both.
    receipts = SessionWorkspacePreservation.objects.filter(session=session).exclude(storage_key="")
    roots.update(receipts.values_list("storage_key", flat=True))
    roots.update(live_upload_keys(session))
    if key is not None:
        roots.add(key)
    roots.update(WorkspaceSnapshotMigration.objects.filter(
        source__session=session, source__storageKey__in=roots, archive__session=session,
    ).values_list("archive__storageKey", flat=True))
    return roots
