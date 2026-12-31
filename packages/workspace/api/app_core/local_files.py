"""Verified, bounded handoff between personal attachments and Local commands."""
import base64
from contextlib import contextmanager
from hashlib import sha256
from io import BytesIO
from pathlib import PurePosixPath
import re

from . import artifact_publish as publication
from .artifact_publish import ArtifactPublishError
from .artifact_storage import ArtifactStorageError
from .assets import DeferredInputResolutionError
from .chat_inputs import admitted_attachment
from .deferred_input import DeferredInputBindingError, resolved_input_storage
from .models import ArtifactPublication
from .supplement_inputs import verified_copy
from .workspace_run_lease import guard_workspace_run


MAX_LOCAL_FILE_BYTES = 2 * 1024 * 1024


def _personal_input(run, ref, before_sequence=None):
    item = admitted_attachment(run, ref, before_sequence=before_sequence)
    if not item or item["inputIdentity"]["ownerKind"] not in {"userLibraryObject", "artifact"}:
        raise ArtifactPublishError("artifact_scope_mismatch", 403)
    if item["sizeBytes"] > MAX_LOCAL_FILE_BYTES:
        raise ArtifactPublishError("artifact_size_invalid", 413)
    return item


def input_file(run, ref):
    item = _personal_input(run, ref)
    suffix = PurePosixPath(item["displayName"]).suffix
    name = "input" + (suffix if re.fullmatch(r"\.[A-Za-z0-9]{1,16}", suffix) else "")
    try:
        _, source = resolved_input_storage(run, ref, run.authorization.digest)
        with verified_copy(source, item["sizeBytes"], item["inputIdentity"]["sha256"]) as verified:
            return {"name": name, "data": base64.b64encode(verified.read()).decode("ascii")}
    except (DeferredInputBindingError, DeferredInputResolutionError, FileNotFoundError) as error:
        raise ArtifactPublishError("artifact_input_unavailable", 403) from error
    except ArtifactStorageError as error:
        raise publication._publication_storage_error(error) from error


def publish_output(lease, key, filename, data: bytes, recheck) -> dict:
    if not isinstance(data, bytes) or len(data) > MAX_LOCAL_FILE_BYTES:
        raise ArtifactPublishError("artifact_size_invalid", 413)
    return _output(lease, key, filename, data, recheck)


def recover_output(lease, key, filename, recheck) -> dict | None:
    return _output(lease, key, filename, None, recheck)


def _output(lease, key, filename, data, recheck):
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
        declared = _personal_input(run, ref, intent.sequence) if ref else None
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
                    or (ref and _personal_input(current, ref, intent.sequence) != declared)):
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
