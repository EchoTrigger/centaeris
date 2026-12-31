"""Durable exact-key fences shared by snapshot publishers and collectors."""
import hashlib
import json
from pathlib import Path
import uuid

from django.core.files.storage import default_storage
from django.db import connection, transaction
from django.utils import timezone

from .models import Session, StorageCleanupRetry, WorkspaceSnapshotObject, WorkspaceSnapshotUpload, new_workspace_publication_token
from .resource_commit import require_durable_commit
from . import workspace_directory
from .runtime_contract import require_opaque_ref, require_sha256, session_workspace_for_session, validate_session_workspace
from .workspace_snapshot import MAX_WORKSPACE_SNAPSHOT_BYTES, SnapshotValidationError, validate_snapshot_stream
from .storage_gc_retry import rearm_storage_key


class SessionWorkspaceError(RuntimeError):
    """An archived publication cannot safely be changed."""



def _read_exact(source, size):
    result = bytearray()
    while len(result) < size:
        chunk = source.read(size - len(result))
        if not chunk:
            raise SessionWorkspaceError("session_workspace_upload_truncated")
        result.extend(chunk)
    return bytes(result)


def validate_archived_upload(source, length, run):
    """Verify a historical upload in isolation. Its lease conveys no write authority."""
    fields = {"snapshotSha256", "snapshotSizeBytes", "expandedSizeBytes", "fileCount"}
    expected = fields | {"schema", "snapshotEncoding", "jobId", "agentRunId", "leaseOwner", "authorizationDigest"}
    try:
        size = int.from_bytes(_read_exact(source, 4), "big")
        if not 0 < size <= 64 * 1024 or length < 4 + size:
            raise ValueError
        body = json.loads(_read_exact(source, size).decode("utf-8"))
        if body["schema"] == "runtime.execution_workspace.stage.v2":
            expected.add("checkpointId")
            require_opaque_ref("checkpointId", body["checkpointId"])
        elif body["schema"] != "runtime.session_workspace.commit.v2":
            raise ValueError
        require_opaque_ref("agentRunId", body["agentRunId"])
        require_sha256("authorizationDigest", body["authorizationDigest"])
        owner = body["leaseOwner"]
        if (set(body) != expected or body["agentRunId"] != run.pk
                or body["authorizationDigest"] != run.authorization.digest
                or body["jobId"] != f"agent_run.lifecycle:{run.pk}"
                or not isinstance(owner, str) or not 16 <= len(owner.encode()) <= 160
                or any(ord(c) < 32 or 127 <= ord(c) < 160 for c in owner)):
            raise ValueError
        descriptor = {field: body[field] for field in fields}
        validate_session_workspace({"generation": 1, **descriptor})
        stored = descriptor["snapshotSizeBytes"]
        allowed = {"tarZstdV1", workspace_directory.ENCODING} if stored else {"frameV1"}
        if (body["snapshotEncoding"] not in allowed or stored > MAX_WORKSPACE_SNAPSHOT_BYTES
                or body["fileCount"] > 2_147_483_647 or length != 4 + size + stored):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise SessionWorkspaceError("session_workspace_upload_invalid") from None
    descriptor["encoding"] = body["snapshotEncoding"]
    if descriptor["encoding"] == workspace_directory.ENCODING:
        if stored > workspace_directory.RECEIPT_LIMIT:
            raise SnapshotValidationError("workspace directory receipt exceeds its budget")
        data = _read_exact(source, stored)
        if source.read(1):
            raise SnapshotValidationError("trailing workspace directory bytes")
        workspace_directory.verify_receipt(data, descriptor)
    else:
        validate_snapshot_stream(source, descriptor)
    return body


def key_digest(key):
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def _object(session, run, key, kind):
    digest = key_digest(key)
    previous = StorageCleanupRetry.objects.filter(pk=digest, collector="workspaceSnapshot", state="cleaned").first()
    object, _ = WorkspaceSnapshotObject.objects.get_or_create(keyDigest=digest,
        defaults={"storageKey": key, "session": session, "kind": kind})
    if object.storageKey != key or object.session_id != session.pk or object.kind != kind:
        raise SessionWorkspaceError("session_workspace_publication_identity_invalid")
    if object.state != "live" or previous is not None:
        if (not session.workspaceBaselineKnown
                or session_workspace_for_session(session) != run.authorization.payload["sessionWorkspace"]):
            raise SessionWorkspaceError("session_workspace_baseline_conflict")
        object.publicationToken = new_workspace_publication_token()
        object.state, object.collectedAt = "live", None
        object.save(update_fields=["publicationToken","state","collectedAt","updatedAt"])
    if not object.registered:
        object.registered=True
        object.save(update_fields=["registered","updatedAt"])
    rearm_storage_key(key,"workspaceSnapshot",object.publicationToken)
    return object


def register_upload(session, run, body, final_key, temporary_path):
    """The caller owns Session ownership locks before either namespace can be used."""
    require_durable_commit(connection, SessionWorkspaceError("session_workspace_durability_required"))
    if (run.session_id != session.pk or run.workspace_id != session.workspace_id
            or body["jobId"] != f"agent_run.lifecycle:{run.pk}"
            or body["authorizationDigest"] != run.authorization.digest
            or session.status == "deleted" or session.purgedAt is not None):
        raise SessionWorkspaceError("session_workspace_publication_identity_invalid")
    temporary_key = Path(temporary_path).relative_to(Path(default_storage.path(""))).as_posix()
    final = _object(session, run, final_key, "snapshot")
    if (body.get("snapshotEncoding") == "directoryV1" and final.snapshotEncoding != "directoryV1"
            and not default_storage.exists(final_key)):
        final.snapshotEncoding = "directoryV1"
        final.save(update_fields=["snapshotEncoding", "updatedAt"])
    temporary = _object(session, run, temporary_key, "temporary")
    return WorkspaceSnapshotUpload.objects.create(id=uuid.uuid4().hex, finalObject=final,
        temporaryObject=temporary, agent_run=run, jobId=body["jobId"], leaseOwner=body["leaseOwner"],
        authorizationDigest=body["authorizationDigest"],finalPublicationToken=final.publicationToken,
        temporaryPublicationToken=temporary.publicationToken).pk


def require_upload_live(upload_id, final_key):
    upload = WorkspaceSnapshotUpload.objects.select_related("finalObject", "temporaryObject").filter(pk=upload_id).first()
    if upload is None:
        raise SessionWorkspaceError("session_workspace_publication_expired")
    if upload.finalObject.storageKey != final_key or upload.state == "abandoned":
        raise SessionWorkspaceError("session_workspace_publication_identity_invalid")
    if (upload.finalObject.state != "live" or upload.temporaryObject.state != "live"
            or upload.finalPublicationToken != upload.finalObject.publicationToken
            or upload.temporaryPublicationToken != upload.temporaryObject.publicationToken):
        raise SessionWorkspaceError("session_workspace_publication_collected")
    if StorageCleanupRetry.objects.filter(pk=upload.finalObject_id, collector="workspaceSnapshot", state="cleaned",
            publicationToken=upload.finalPublicationToken).exists():
        raise SessionWorkspaceError("session_workspace_publication_collected")


def mark_published(upload_id, state):
    WorkspaceSnapshotUpload.objects.filter(pk=upload_id).update(state=state, updatedAt=timezone.now())


def finish_upload(upload_id):
    now = timezone.now()
    upload=WorkspaceSnapshotUpload.objects.select_related("temporaryObject").filter(pk=upload_id).first()
    if upload is None:
        return
    with transaction.atomic():
        Session.objects.select_for_update().get(pk=upload.temporaryObject.session_id)
        WorkspaceSnapshotUpload.objects.filter(pk=upload_id,state="streaming").update(state="abandoned",updatedAt=now)
        WorkspaceSnapshotUpload.objects.filter(pk=upload_id).update(finishedAt=now)
        if not default_storage.exists(upload.temporaryObject.storageKey):
            WorkspaceSnapshotObject.objects.filter(pk=upload.temporaryObject_id,publicationToken=upload.temporaryPublicationToken,
                state="live").update(state="collected",collectedAt=now,updatedAt=now)


def live_upload_keys(session):
    """A missing historical lease never establishes that an upload is safe to drop."""
    uploads = WorkspaceSnapshotUpload.objects.filter(
        finalObject__session=session, state__in=("streaming", "staged"),
    ).values_list("finalObject__storageKey", "temporaryObject__storageKey")
    return {key for pair in uploads for key in pair}


def collect_key(session, key, *, kind):
    """Invalidate the current incarnation under the caller's owner lock."""
    require_durable_commit(connection, SessionWorkspaceError("session_workspace_durability_required"))
    object, _ = WorkspaceSnapshotObject.objects.get_or_create(keyDigest=key_digest(key),
        defaults={"storageKey": key, "session": session, "kind": kind})
    if object.storageKey != key or object.session_id != session.pk or object.kind != kind:
        raise SessionWorkspaceError("session_workspace_publication_identity_invalid")
    if object.state != "collected":
        object.state, object.collectedAt = "collected", timezone.now()
        object.save(update_fields=["state", "collectedAt", "updatedAt"])
    return object


def require_collected_incarnation(session, key, token):
    return WorkspaceSnapshotObject.objects.filter(pk=key_digest(key),session=session,state="collected",publicationToken=token).exists()


def retire_upload_metadata(session, cutoff):
    """Retire expired request tokens; selected snapshot refs do not need upload rows."""
    uploads=WorkspaceSnapshotUpload.objects.filter(finalObject__session=session,updatedAt__lte=cutoff)
    live=live_upload_keys(session)
    for upload in uploads.select_related("finalObject","temporaryObject"):
        if upload.finalObject.storageKey in live or upload.temporaryObject.storageKey in live:
            continue
        final = upload.finalObject
        if (final.snapshotEncoding == "directoryV1" and upload.state in ("streaming", "abandoned")
                and session.workspaceStorageKey != final.storageKey
                and not default_storage.exists(final.storageKey)
                and not final.finalUploads.filter(
                    finalPublicationToken=upload.finalPublicationToken, state__in=("staged", "committed"),
                ).exists()):
            WorkspaceSnapshotObject.objects.filter(
                pk=final.pk, state="live", publicationToken=upload.finalPublicationToken,
            ).update(state="collected", collectedAt=cutoff, updatedAt=cutoff)
        upload.delete()
    temporary=WorkspaceSnapshotObject.objects.filter(session=session,kind="temporary",state="collected",
        collectedAt__lte=cutoff,temporaryUpload__isnull=True,finalUploads__isnull=True)
    for object in temporary:
        if not default_storage.exists(object.storageKey):
            StorageCleanupRetry.objects.filter(pk=object.pk,collector="workspaceSnapshot",state="cleaned",
                publicationToken=object.publicationToken).delete()
            object.delete()
