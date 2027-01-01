"""Verified, bounded handoff between personal attachments and Local commands."""
import base64
from contextlib import contextmanager
from hashlib import sha256
from io import BytesIO
from pathlib import PurePosixPath
import re

from django.db.models import Exists, OuterRef, Q

from . import artifact_publish as publication
from .artifact_publish import ArtifactPublishError
from .artifact_storage import ArtifactStorageError
from .assets import DeferredInputResolutionError
from .chat_inputs import admitted_attachment, consumed_supplements
from .deferred_input import DeferredInputBindingError, resolved_input_storage
from .models import ArtifactPublication, SessionEvent
from .note_content import content_source
from .session_event import verified_published_artifact
from .supplement_inputs import verified_copy
from .workspace_access import active_workspace_memberships
from .workspace_run_lease import guard_workspace_run


MAX_LOCAL_FILE_BYTES = 2 * 1024 * 1024


def _output_events(run):
    membership = active_workspace_memberships(run.user_id).filter(
        Q(revoked_at__isnull=True) | Q(revoked_at__lt=OuterRef("agent_run__createdAt")),
        pk=run.membership_ref, workspace_id=run.workspace_id,
    )
    return SessionEvent.objects.filter(
        Exists(membership), agent_run__membership_ref=run.membership_ref,
        workspace_id=run.workspace_id, session_id=run.session_id, session_level=False,
        agent_run__workspace_id=run.workspace_id, agent_run__session_id=run.session_id,
        agent_run__user_id=run.user_id, agent_run__status="completed",
        agent_run__authorization__isnull=False, payload__type="artifact_published",
    ).select_related("agent_run__authorization").only(
        "payload", "sequence", "agent_run__user_id", "agent_run__workspace_id",
        "agent_run__session_id", "agent_run__authorization__digest",
    )


def _verified_output(event, receipt):
    artifact = verified_published_artifact(event.agent_run, event.payload["payload"], receipt)
    if (receipt.authorizationDigest != event.agent_run.authorization.digest
            or artifact.deletedAt or artifact.createdBy_id != event.agent_run.user_id
            or artifact.sizeBytes > MAX_LOCAL_FILE_BYTES):
        raise ValueError("unavailable_output")
    return artifact


def prior_outputs(run, recent_files):
    if len(recent_files) == recent_files.maxlen:
        oldest_turn = recent_files[0][1]
        recent_files = [entry for entry in recent_files if entry[1] != oldest_turn]
    files = {}
    events = _output_events(run).filter(
        agent_run_id__in={run_id for run_id, _, _ in recent_files},
        payload__payload__artifactRef__in=[ref for _, _, ref in recent_files],
    ).order_by("sequence")
    for event in events:
        files.setdefault((event.agent_run_id, event.payload["payload"]["artifactRef"]), event)
    receipts = ArtifactPublication.objects.select_related("artifact").in_bulk(
        event.payload["payload"]["publicationId"] for event in files.values()
    )
    outputs = []
    for run_id, turn, ref in reversed(recent_files):
        try:
            event = files[run_id, ref]
            data = event.payload["payload"]
            if turn <= event.sequence:
                raise ValueError("unavailable_output")
            artifact = _verified_output(event, receipts[data["publicationId"]])
        except (KeyError, ValueError):
            # A partial reply could turn an ambiguous choice into a silent default.
            return [item for item in outputs if item["turn"] != turn]
        outputs.append({"inputRef": data["artifactRef"], "filename": artifact.displayName, "turn": turn,
                        "eventId": event.pk, "sha256": artifact.sha256, "generation": artifact.contentGeneration})
    return outputs


def previous_artifact(run, ref, outputs, *, before_sequence=None):
    selected = next((item for item in outputs if item["inputRef"] == ref), None)
    if (not selected or run.authorization.payload["messageAssetRefs"]
            or any(item["attachments"] for item in consumed_supplements(run, before_sequence=before_sequence))):
        raise ArtifactPublishError("artifact_scope_mismatch", 403)
    return checked_artifacts(run, [selected])[ref]


def checked_artifacts(run, outputs):
    # A new attachment changes selection, not authority over already staged files.
    events = _output_events(run).in_bulk(item["eventId"] for item in outputs)
    receipts = ArtifactPublication.objects.select_related("artifact").in_bulk(
        event.payload["payload"]["publicationId"] for event in events.values()
    )
    artifacts = {}
    for item in outputs:
        try:
            event = events[item["eventId"]]
            artifact = _verified_output(event, receipts[event.payload["payload"]["publicationId"]])
        except (KeyError, ValueError) as exc:
            raise ArtifactPublishError("artifact_input_unavailable", 403) from exc
        ref = item["inputRef"]
        if (ref != f"artifact:{artifact.pk}" or item["filename"] != artifact.displayName
                or item["sha256"] != artifact.sha256 or item["generation"] != artifact.contentGeneration):
            raise ArtifactPublishError("artifact_scope_mismatch", 403)
        artifacts[ref] = artifact
    return artifacts


def _personal_input(run, ref, before_sequence=None):
    item = admitted_attachment(run, ref, before_sequence=before_sequence)
    if not item or item["inputIdentity"]["ownerKind"] not in {"userLibraryObject", "artifact"}:
        raise ArtifactPublishError("artifact_scope_mismatch", 403)
    if item["sizeBytes"] > MAX_LOCAL_FILE_BYTES:
        raise ArtifactPublishError("artifact_size_invalid", 413)
    return item


def input_name(filename):
    suffix = PurePosixPath(filename).suffix
    return "input" + (suffix if re.fullmatch(r"\.[A-Za-z0-9]{1,16}", suffix) else "")


def input_file(run, ref, *, previous=None):
    try:
        if previous is None:
            item = _personal_input(run, ref)
            _, source = resolved_input_storage(run, ref, run.authorization.digest)
            filename, size, digest = item["displayName"], item["sizeBytes"], item["inputIdentity"]["sha256"]
        else:
            source = content_source(previous)
            filename, size, digest = previous.displayName, previous.sizeBytes, previous.sha256
        with verified_copy(source, size, digest) as verified:
            return {"name": input_name(filename), "data": base64.b64encode(verified.read()).decode("ascii")}
    except (DeferredInputBindingError, DeferredInputResolutionError, FileNotFoundError) as error:
        raise ArtifactPublishError("artifact_input_unavailable", 403) from error
    except ArtifactStorageError as error:
        raise publication._publication_storage_error(error) from error


def publish_output(lease, key, filename, data: bytes, recheck, *, prior=()) -> dict:
    if not isinstance(data, bytes) or len(data) > MAX_LOCAL_FILE_BYTES:
        raise ArtifactPublishError("artifact_size_invalid", 413)
    return _output(lease, key, filename, data, recheck, prior)


def recover_output(lease, key, filename, recheck, *, prior=()) -> dict | None:
    return _output(lease, key, filename, None, recheck, prior)


def _output(lease, key, filename, data, recheck, prior):
    with guard_workspace_run(lease) as run:
        recheck(run)
        intent = run.events.filter(
            payload__type="tool_call", payload__payload__callId=key,
            payload__payload__toolName="exec_command", payload__payload__providerId="workspace",
        ).first()
        args = intent.payload["payload"]["normalizedInput"] if intent else {}
        if set(args) != {"cmd", "input_ref", "output_file"} or args["output_file"] != filename:
            raise ArtifactPublishError("artifact_scope_mismatch", 403)
        ref = args["input_ref"]
        # The local action guard revalidates a frozen prior publication at each handoff.
        attached = ref and not any(entry["inputRef"] == ref for entry in prior)
        declared = _personal_input(run, ref, intent.sequence) if attached else None
        identity = publication._publication_id([run.pk, key])
        if data is None:
            # Without an acknowledged command output, only an existing PUT may be observed.
            saved = ArtifactPublication.objects.select_related("artifact").filter(
                publicationId=identity, agent_run=run, toolCallId=key,
            ).first()
            if not saved or not saved.artifact or not saved.artifact.storageWriteStarted:
                return None
            size, digest = saved.sizeBytes, saved.sha256
        else:
            size, digest = len(data), "sha256:" + sha256(data).hexdigest()
        metadata = publication._validate_publication_metadata({
            "schema": publication.ARTIFACT_PUBLICATION_SCHEMA, "publicationId": identity,
            "agentRunId": run.pk, "authorizationDigest": run.authorization.digest,
            "toolCallId": key, "filename": filename, "sizeBytes": size, "sha256": digest,
        })
        _, artifact = publication._prepare_publication(run, metadata)

    @contextmanager
    def guard():
        with guard_workspace_run(lease) as current:
            recheck(current)
            if (current.authorization.digest != metadata["authorizationDigest"]
                    or (attached and _personal_input(current, ref, intent.sequence) != declared)):
                raise ArtifactPublishError("artifact_scope_mismatch", 403)
            yield

    def source():
        if data is None:
            raise ArtifactPublishError("artifact_storage_write_unresolved", 500)
        return BytesIO(data)

    receipt, artifact = publication._store_and_publish_artifact(
        run, metadata, artifact, open_source=source, guard=guard, recover_lost_put=True,
    )
    return publication.publication_response(receipt, artifact)
