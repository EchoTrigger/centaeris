import hashlib
import json
import mimetypes
import os
import unicodedata
from contextlib import ExitStack, contextmanager
from tempfile import TemporaryFile

from django.conf import settings

from django.core.files import File
from django.core.files.storage import default_storage
from django.db import connection, transaction
from django.utils import timezone

from .artifact_storage import (
    ARTIFACT_CHUNK_BYTES,
    MAX_ARTIFACT_BYTES,
    ArtifactLocator,
    ArtifactObjectMissing,
    ArtifactStorageError,
    ArtifactStorageIntegrityError,
    ArtifactWriteRejected,
    bind_verified_version,
    rustfs_store,
    verify_artifact_bytes,
)
from .assets import _sync_directory, delete_stored_object, safe_filename
from .models import (
    Artifact,
    ArtifactPublication,
    ArtifactStorageBackend,
    AgentRunAuthorization,
    AgentRun,
    Session,
    UserLibraryLink,
    UserLibraryObject,
    new_artifact_id,
    new_library_object_id,
)
from .resource_commit import require_durable_commit
from .runtime_contract import authorization_digest
from .workspace_access import agent_run_membership_is_current, shared_submission_membership_for


ARTIFACT_PUBLICATION_SCHEMA = "artifact.publication.v1"
ARTIFACT_PUBLICATION_STATUS_SCHEMA = "artifact.publication.status.v1"
ARTIFACT_PUBLICATION_FIELDS = {
    "schema",
    "publicationId",
    "agentRunId",
    "authorizationDigest",
    "toolCallId",
    "filename",
    "sizeBytes",
    "sha256",
}
ARTIFACT_PUBLICATION_STATUS_FIELDS = {
    "schema",
    "publicationId",
    "agentRunId",
    "authorizationDigest",
    "toolCallId",
}
MAX_METADATA_BYTES = 64 * 1024
AGENT_RUN_API_ARTIFACT_BYTES = 8 * 1024 * 1024
AGENT_RUN_API_TOTAL_ARTIFACT_BYTES = 16 * 1024 * 1024
AGENT_RUN_API_ARTIFACT_COUNT = 4


class ArtifactPublishError(Exception):
    def __init__(self, code: str, status: int = 409):
        super().__init__(code)
        self.code = code
        self.status = status


def _ingest_artifact_library_copy(artifact: Artifact, user, *, verified_source=None) -> None:
    """Copy published artifact bytes into the user library as a durable savedArtifact.

    Idempotent on (sourceKind=artifact, sourceRefId=artifact.id): if a provenance
    link already exists the copy is left untouched, so replays never duplicate
    bytes nor resurrect a previously deleted library object. Caller must hold the
    artifact row lock in the same transaction; any failure raises so the caller
    transaction aborts and the publication stays staging.
    """
    existing_link = (
        UserLibraryLink.objects.select_related("libraryObject")
        .filter(
            sourceKind="artifact",
            sourceRefId=artifact.id,
            libraryObject__owner=user,
        )
        .first()
    )
    if existing_link is not None:
        return
    library_id = new_library_object_id()
    storage_key = f"users/{user.id}/library/{library_id}/{artifact.safeFilename}"
    with ExitStack() as files:
        if verified_source is None:
            if not artifact.storageKey or not default_storage.exists(artifact.storageKey):
                raise ArtifactPublishError("stored_object_not_available", 409)
            verified_source = files.enter_context(default_storage.open(artifact.storageKey, "rb"))
        stored_key = default_storage.save(
            storage_key,
            File(verified_source, name=artifact.safeFilename),
        )
    if stored_key != storage_key:
        delete_stored_object(stored_key)
        raise ArtifactPublishError("library_storage_key_conflict", 409)
    # The source was verified on upload (or staging recovery). A successful
    # storage save is the copy boundary; do not reopen both objects to hash them.
    try:
        item = UserLibraryObject.objects.create(
            id=library_id,
            owner=user,
            displayName=artifact.displayName,
            objectKind="savedArtifact",
            contentType=artifact.contentType,
            sizeBytes=artifact.sizeBytes,
            sha256=artifact.sha256,
            storageKey=storage_key,
            status="ready",
            contentGeneration=1,
        )
        UserLibraryLink.objects.create(
            libraryObject=item,
            sourceKind="artifact",
            sourceRefId=artifact.id,
        )
    except Exception:
        delete_stored_object(storage_key)
        raise


def publish_artifact(request) -> tuple[ArtifactPublication, Artifact]:
    metadata = _decode_publication_body(request)
    agent_run = _bound_agent_run(metadata)
    publication, artifact = _prepare_publication(agent_run, metadata)
    if publication.status == "published":
        _verify_publication_artifact(artifact)
        return publication, artifact

    if artifact.storageBackendId == ArtifactStorageBackend.RUSTFS_PRIMARY:
        return _publish_rustfs_artifact(request, agent_run, metadata, artifact)
    with _stage_artifact(request, artifact) as (final_path, temporary):
        with transaction.atomic():
            publication, locked = _lock_publication(agent_run, metadata, artifact)
            _install_staged_artifact(locked, final_path, temporary)
            return _finish_publication(publication, locked, agent_run)


def _lock_publication(agent_run, metadata, expected):
    membership = shared_submission_membership_for(agent_run.user, agent_run.workspace_id)
    if membership is None or membership.pk != agent_run.membership_ref:
        raise ArtifactPublishError("artifact_scope_mismatch", 403)
    api_run = agent_run.session.purpose == "agentRunApi"
    remote = expected.storageBackendId == ArtifactStorageBackend.RUSTFS_PRIMARY
    try:
        session = (
            Session.objects.select_for_update(no_key=not api_run).get(pk=agent_run.session_id)
            if api_run or remote else agent_run.session
        )
        run = AgentRun.objects.select_for_update().get(pk=agent_run.pk)
        publication = ArtifactPublication.objects.select_for_update().get(
            publicationId=metadata["publicationId"]
        )
        artifact = Artifact.objects.select_for_update().get(pk=expected.pk)
    except (Session.DoesNotExist, AgentRun.DoesNotExist, ArtifactPublication.DoesNotExist, Artifact.DoesNotExist) as error:
        raise ArtifactPublishError("artifact_publication_state_conflict") from error
    if run.membership_ref != membership.pk:
        raise ArtifactPublishError("artifact_scope_mismatch", 403)
    _require_idempotent_publication(publication, run, metadata)
    if (
        publication.artifact_id != artifact.pk
        or artifact.agent_run_id != run.pk
        or artifact.workspace_id != run.workspace_id
        or artifact.session_id != run.session_id
        or session.pk != run.session_id
        or artifact.createdBy_id != run.user_id
        or artifact.storageKey != expected.storageKey
        or artifact.storageBackendId != expected.storageBackendId
        or artifact.contentGeneration != expected.contentGeneration
        or artifact.deletionGeneration != expected.deletionGeneration
    ):
        raise ArtifactPublishError("artifact_publication_state_conflict")
    _require_artifact_bytes(artifact, metadata)
    if publication.status not in {"staging", "published"}:
        raise ArtifactPublishError("artifact_publication_state_conflict")
    if artifact.status not in {"staging", "published"} or artifact.deletedAt is not None:
        raise ArtifactPublishError("artifact_publish_state_conflict")
    if artifact.status == "staging" and publication.status == "published":
        raise ArtifactPublishError("artifact_publication_state_conflict")
    _require_agent_run_api_authority(run)
    if artifact.status == "staging":
        if (api_run or remote) and run.status not in {"queued", "running"}:
            raise ArtifactPublishError("artifact_run_terminal")
        if remote and (session.deletedAt is not None or session.purgedAt is not None):
            raise ArtifactPublishError("artifact_publish_state_conflict")
    return publication, artifact


def _finish_publication(publication, artifact, agent_run, *, verified_source=None):
    if publication.status == "published":
        return publication, artifact
    if artifact.status == "staging":
        if agent_run.session.purpose != "agentRunApi":
            _ingest_artifact_library_copy(artifact, agent_run.user, verified_source=verified_source)
        artifact.status = "published"
        artifact.publishedAt = timezone.now()
        artifact.failureReason = ""
        artifact.save(update_fields=["status", "publishedAt", "failureReason"])
    publication.status = "published"
    publication.publishedAt = timezone.now()
    publication.save(update_fields=["status", "publishedAt"])
    return publication, artifact


def _publish_rustfs_artifact(request, agent_run, metadata, artifact):
    try:
        store = rustfs_store()
    except ArtifactStorageError as error:
        raise _publication_storage_error(error) from error
    with ExitStack() as files:
        source = None
        dispatch = False
        if not artifact.storageWriteStarted:
            os.makedirs(settings.MEDIA_ROOT, exist_ok=True)
            source = files.enter_context(TemporaryFile(dir=settings.MEDIA_ROOT))
            _write_verified_upload(request, artifact, source)
            source.seek(0)
            with transaction.atomic(durable=True):
                _, artifact = _lock_publication(agent_run, metadata, artifact)
                if not artifact.storageWriteStarted:
                    require_durable_commit(connection, ArtifactPublishError("artifact_storage_durability_required"))
                    artifact.storageWriteStarted = True
                    artifact.save(update_fields=["storageWriteStarted"])
                    dispatch = True
        try:
            if dispatch:
                locator = store.put(artifact, source)
                source.seek(0)
            elif artifact.storageVersionId is not None:
                locator = ArtifactLocator.from_artifact(artifact)
            else:
                # An earlier request may still be reaching RustFS. Observe its
                # winner without dispatching a second conditional write.
                locator = store.find_version(artifact)
            recovered_copy = None
            if source is None and artifact.status == "staging" and agent_run.session.purpose != "agentRunApi":
                os.makedirs(settings.MEDIA_ROOT, exist_ok=True)
                recovered_copy = files.enter_context(TemporaryFile(dir=settings.MEDIA_ROOT))
            verify_artifact_bytes(locator, artifact.sizeBytes, artifact.sha256, copy_to=recovered_copy)
        except ArtifactWriteRejected as error:
            # Only the dispatch owner can clear a known unsuccessful attempt.
            Artifact.objects.filter(
                pk=artifact.pk, storageVersionId__isnull=True, storageWriteStarted=True,
                contentGeneration=artifact.contentGeneration,
            ).update(storageWriteStarted=False)
            raise ArtifactPublishError(str(error), 500) from error
        except ArtifactStorageError as error:
            raise _publication_storage_error(error) from error

        if artifact.storageVersionId is None and not bind_verified_version(artifact, locator):
            raise ArtifactPublishError("artifact_publication_state_conflict")
        with transaction.atomic():
            publication, locked = _lock_publication(agent_run, metadata, artifact)
            if locked.storageVersionId != locator.version_id:
                raise ArtifactPublishError("artifact_publication_state_conflict")
            return _finish_publication(publication, locked, agent_run, verified_source=source or recovered_copy)


def _write_verified_upload(request, artifact, destination):
    reader = _HashingReader(request, artifact.sizeBytes)
    while chunk := reader.read(ARTIFACT_CHUNK_BYTES):
        destination.write(chunk)
    reader.require_complete(artifact.sha256)


@contextmanager
def _stage_artifact(request, artifact):
    """Check the exact stored winner or hash an exclusively owned local stage."""
    storage_key = artifact.storageKey
    final_path = default_storage.path(storage_key)
    if artifact.status == "published" or default_storage.exists(storage_key):
        verify_stored_object(storage_key, artifact.sizeBytes, artifact.sha256, durable=True)
        yield final_path, None
        return
    parent = os.path.dirname(final_path)
    os.makedirs(parent, exist_ok=True)
    # Closing the unnamed inode also reclaims bytes on abrupt process exit.
    descriptor = os.open(parent, os.O_TMPFILE | os.O_WRONLY, 0o600)
    with os.fdopen(descriptor, "wb") as temporary:
        _write_verified_upload(request, artifact, temporary)
        temporary.flush()
        os.fsync(temporary.fileno())
        yield final_path, temporary


def _link_artifact_stage(temporary, final_path):
    parent = os.open(os.path.dirname(final_path), os.O_RDONLY | os.O_DIRECTORY)
    try:
        # A directory fd selects linkat. Follow the procfs descriptor link to
        # publish the still-open inode, with exclusive destination semantics.
        os.link(f"/proc/self/fd/{temporary.fileno()}", os.path.basename(final_path),
                dst_dir_fd=parent, follow_symlinks=True)
    finally:
        os.close(parent)


def _install_staged_artifact(artifact, final_path, temporary):
    """Install verified bytes without replacing a winner, under the state locks."""
    if temporary is None:
        # Existing bytes were already verified outside these locks. Deletion can
        # race that read, so check their exact bound key is still present.
        if not default_storage.exists(artifact.storageKey):
            raise ArtifactPublishError("artifact_storage_missing")
    else:
        installed = False
        if artifact.status == "staging":
            try:
                _link_artifact_stage(temporary, final_path)
                installed = True
            except FileExistsError:
                pass
        if not installed:
            verify_stored_object(artifact.storageKey, artifact.sizeBytes, artifact.sha256, durable=True)
    _sync_directory(os.path.dirname(final_path))


def published_artifact(body: dict) -> tuple[ArtifactPublication, Artifact] | None:
    metadata = _validate_status_request(body)
    agent_run = _bound_agent_run(metadata)
    publication = (
        ArtifactPublication.objects.select_related("artifact")
        .filter(publicationId=metadata["publicationId"])
        .first()
    )
    if publication is None:
        return None
    _require_idempotent_publication(publication, agent_run, metadata)
    if publication.status != "published" or publication.artifact is None:
        return None
    artifact = publication.artifact
    _verify_publication_artifact(artifact)
    return publication, artifact


def publication_response(publication: ArtifactPublication, artifact: Artifact) -> dict:
    return {
        "schema": "artifact.publication.result.v1",
        "publicationId": publication.publicationId,
        "artifactRef": f"artifact:{artifact.id}",
        "filename": publication.filename,
        "contentType": artifact.contentType,
        "sizeBytes": publication.sizeBytes,
        "sha256": publication.sha256,
    }


def _decode_publication_body(request) -> dict:
    content_length = request.META.get("CONTENT_LENGTH")
    try:
        content_length = int(content_length)
    except (TypeError, ValueError) as error:
        raise ArtifactPublishError("artifact_publication_content_length_invalid", 400) from error
    prefix = _read_exact(request, 4)
    metadata_length = int.from_bytes(prefix, "big")
    if metadata_length <= 0 or metadata_length > MAX_METADATA_BYTES:
        raise ArtifactPublishError("artifact_publication_metadata_length_invalid", 400)
    try:
        metadata = json.loads(_read_exact(request, metadata_length).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ArtifactPublishError("artifact_publication_metadata_invalid", 400) from error
    metadata = _validate_publication_metadata(metadata)
    if content_length != 4 + metadata_length + metadata["sizeBytes"]:
        raise ArtifactPublishError("artifact_publication_content_length_mismatch", 400)
    return metadata


def _read_exact(request, size: int) -> bytes:
    chunks = []
    remaining = size
    while remaining:
        chunk = request.read(remaining)
        if not chunk:
            raise ArtifactPublishError("artifact_publication_body_truncated", 400)
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _validate_publication_metadata(body: dict) -> dict:
    if not isinstance(body, dict) or set(body) != ARTIFACT_PUBLICATION_FIELDS:
        raise ArtifactPublishError("artifact_publication_fields_mismatch", 400)
    if body.get("schema") != ARTIFACT_PUBLICATION_SCHEMA:
        raise ArtifactPublishError("artifact_publication_schema_mismatch", 400)
    _validate_identity_fields(body)
    filename = body.get("filename")
    if (
        not isinstance(filename, str)
        or not filename
        or len(filename) > 255
        or filename.strip() != filename
        or unicodedata.normalize("NFC", filename) != filename
        or "/" in filename
        or "\\" in filename
        or filename in {".", ".."}
        or any(ord(char) < 32 or ord(char) == 127 for char in filename)
    ):
        raise ArtifactPublishError("artifact_filename_invalid", 400)
    size_bytes = body.get("sizeBytes")
    if (
        isinstance(size_bytes, bool)
        or not isinstance(size_bytes, int)
        or not 0 <= size_bytes <= MAX_ARTIFACT_BYTES
    ):
        raise ArtifactPublishError("artifact_size_invalid", 400)
    _require_hash(body.get("sha256"), "sha256:", "artifact_sha256_invalid")
    return body


def _validate_status_request(body: dict) -> dict:
    if not isinstance(body, dict) or set(body) != ARTIFACT_PUBLICATION_STATUS_FIELDS:
        raise ArtifactPublishError("artifact_publication_status_fields_mismatch", 400)
    if body.get("schema") != ARTIFACT_PUBLICATION_STATUS_SCHEMA:
        raise ArtifactPublishError("artifact_publication_status_schema_mismatch", 400)
    _validate_identity_fields(body)
    return body


def _validate_identity_fields(body: dict) -> None:
    _require_hash(body.get("publicationId"), "pub_", "artifact_publication_id_invalid")
    _require_hash(
        body.get("authorizationDigest"),
        "sha256:",
        "artifact_authorization_digest_invalid",
    )
    for name in ["agentRunId", "toolCallId"]:
        value = body.get(name)
        if (
            not isinstance(value, str)
            or not value
            or len(value) > 160
            or value.strip() != value
            or any(not (char.isascii() and (char.isalnum() or char in "_-:.")) for char in value)
        ):
            raise ArtifactPublishError(f"artifact_{name}_invalid", 400)
    expected_publication_id = "pub_" + hashlib.sha256(
        json.dumps(
            [body["agentRunId"], body["toolCallId"]],
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    if body["publicationId"] != expected_publication_id:
        raise ArtifactPublishError("artifact_publication_identity_mismatch", 409)


def _require_hash(value, prefix: str, code: str) -> None:
    digest = value.removeprefix(prefix) if isinstance(value, str) and value.startswith(prefix) else ""
    if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
        raise ArtifactPublishError(code, 400)


def _bound_agent_run(body: dict) -> AgentRun:
    try:
        frozen = AgentRunAuthorization.objects.select_related(
            "agent_run__workspace", "agent_run__session", "agent_run__user"
        ).get(agent_run_id=body["agentRunId"])
    except AgentRunAuthorization.DoesNotExist as error:
        raise ArtifactPublishError("artifact_agent_run_not_found", 404) from error
    if not agent_run_membership_is_current(frozen.agent_run):
        raise ArtifactPublishError("artifact_scope_mismatch", 403)
    if authorization_digest(frozen.payload) != frozen.digest:
        raise ArtifactPublishError("artifact_agent_run_authorization_invalid")
    if body["authorizationDigest"] != frozen.digest:
        raise ArtifactPublishError("artifact_scope_mismatch", 403)
    _require_agent_run_api_authority(frozen.agent_run)
    return frozen.agent_run


def _require_agent_run_api_authority(agent_run: AgentRun) -> None:
    if agent_run.session.purpose == "agentRunApi":
        from .agent_run_api_credentials import authority_is_current, credential_for_run

        credential = credential_for_run(agent_run)
        if credential is None or not authority_is_current(credential):
            raise ArtifactPublishError("artifact_scope_mismatch", 403)


def _prepare_publication(
    agent_run: AgentRun, metadata: dict
) -> tuple[ArtifactPublication, Artifact]:
    with transaction.atomic():
        if agent_run.session.purpose == "agentRunApi":
            Session.objects.select_for_update().get(pk=agent_run.session_id)
        locked_agent_run = AgentRun.objects.select_for_update(of=("self",)).select_related(
            "session",
        ).get(id=agent_run.id)
        publication = (
            ArtifactPublication.objects.select_for_update(of=("self",))
            .select_related("artifact")
            .filter(publicationId=metadata["publicationId"])
            .first()
        )
        if publication is not None:
            _require_idempotent_publication(publication, locked_agent_run, metadata)
            if publication.artifact is None:
                raise ArtifactPublishError("artifact_publication_state_conflict")
            return publication, publication.artifact

        if locked_agent_run.session.purpose == "agentRunApi" and locked_agent_run.status not in {"queued", "running"}:
            raise ArtifactPublishError("artifact_run_terminal")

        filename_key = unicodedata.normalize("NFC", metadata["filename"]).casefold()
        artifact = next(
            (
                item
                for item in Artifact.objects.select_for_update().filter(
                    agent_run=locked_agent_run,
                    status__in={"staging", "published"},
                )
                if unicodedata.normalize("NFC", item.displayName).casefold() == filename_key
            ),
            None,
        )
        if artifact is not None:
            _require_artifact_bytes(artifact, metadata, "artifact_filename_conflict")
        else:
            if locked_agent_run.session.purpose == "agentRunApi":
                _require_agent_run_api_artifact_budget(locked_agent_run, metadata["sizeBytes"])
            artifact_id = new_artifact_id()
            try:
                stored_filename = safe_filename(metadata["filename"])
            except ValueError as error:
                raise ArtifactPublishError("artifact_filename_invalid", 400) from error
            content_type = mimetypes.guess_type(metadata["filename"], strict=False)[0]
            artifact = Artifact.objects.create(
                id=artifact_id,
                workspace=locked_agent_run.workspace,
                agent_run=locked_agent_run,
                session=locked_agent_run.session,
                createdBy=locked_agent_run.user,
                displayName=metadata["filename"],
                safeFilename=stored_filename,
                contentType=content_type or "application/octet-stream",
                sizeBytes=metadata["sizeBytes"],
                sha256=metadata["sha256"],
                storageKey=(
                    f"workspaces/{locked_agent_run.workspace_id}/artifacts/"
                    f"{artifact_id}/{stored_filename}"
                ),
                status="staging",
                storageBackendId=ArtifactStorageBackend(settings.ARTIFACT_STORAGE_BACKEND),
            )
        publication = ArtifactPublication.objects.create(
            publicationId=metadata["publicationId"],
            agent_run=locked_agent_run,
            authorizationDigest=metadata["authorizationDigest"],
            toolCallId=metadata["toolCallId"],
            filename=metadata["filename"],
            sizeBytes=metadata["sizeBytes"],
            sha256=metadata["sha256"],
            artifact=artifact,
        )
        return publication, artifact


def _require_agent_run_api_artifact_budget(agent_run: AgentRun, size_bytes: int) -> None:
    # The Run row lock serializes reservations, including unfinished uploads.
    if size_bytes > AGENT_RUN_API_ARTIFACT_BYTES:
        raise ArtifactPublishError("artifact_size_limit_exceeded", 413)
    reserved = list(Artifact.objects.filter(
        agent_run=agent_run, status__in={"staging", "published"},
    ).values_list("sizeBytes", flat=True))
    if len(reserved) >= AGENT_RUN_API_ARTIFACT_COUNT:
        raise ArtifactPublishError("artifact_count_limit_exceeded", 413)
    if sum(reserved) + size_bytes > AGENT_RUN_API_TOTAL_ARTIFACT_BYTES:
        raise ArtifactPublishError("artifact_total_size_limit_exceeded", 413)


def _require_idempotent_publication(
    publication: ArtifactPublication,
    agent_run: AgentRun,
    metadata: dict,
) -> None:
    expected = {
        "agent_run_id": agent_run.id,
        "authorizationDigest": metadata["authorizationDigest"],
        "toolCallId": metadata["toolCallId"],
    }
    if "filename" in metadata:
        expected.update(
            filename=metadata["filename"],
            sizeBytes=metadata["sizeBytes"],
            sha256=metadata["sha256"],
        )
    if any(getattr(publication, name) != value for name, value in expected.items()):
        raise ArtifactPublishError("artifact_publication_idempotency_conflict")


def _require_artifact_bytes(
    artifact: Artifact,
    metadata: dict,
    code: str = "artifact_integrity_mismatch",
) -> None:
    if artifact.sizeBytes != metadata["sizeBytes"] or artifact.sha256 != metadata["sha256"]:
        raise ArtifactPublishError(code)


class _HashingReader:
    def __init__(self, source, size_bytes: int):
        self.source = source
        self.size = size_bytes
        self.remaining = size_bytes
        self.digest = hashlib.sha256()

    def read(self, size: int = -1) -> bytes:
        if self.remaining == 0:
            return b""
        requested = self.remaining if size is None or size < 0 else min(size, self.remaining)
        chunk = self.source.read(requested)
        if not chunk:
            raise ArtifactPublishError("artifact_publication_body_truncated", 400)
        if len(chunk) > requested:
            raise ArtifactPublishError("artifact_publication_content_length_mismatch", 400)
        self.remaining -= len(chunk)
        self.digest.update(chunk)
        return chunk

    def require_complete(self, expected_hash: str) -> None:
        if self.remaining != 0 or f"sha256:{self.digest.hexdigest()}" != expected_hash:
            raise ArtifactPublishError("artifact_integrity_mismatch")
        if self.source.read(1):
            raise ArtifactPublishError("artifact_publication_content_length_mismatch", 400)


def _verify_publication_artifact(artifact):
    if artifact.status != "published" or artifact.deletedAt is not None:
        raise ArtifactPublishError("artifact_publish_state_conflict")
    if artifact.storageBackendId == ArtifactStorageBackend.LOCAL:
        verify_stored_object(artifact.storageKey, artifact.sizeBytes, artifact.sha256)
        return
    try:
        locator = ArtifactLocator.from_artifact(artifact)
        verify_artifact_bytes(locator, artifact.sizeBytes, artifact.sha256)
    except ArtifactStorageError as error:
        raise _publication_storage_error(error) from error


def _publication_storage_error(error):
    if isinstance(error, (ArtifactObjectMissing, ArtifactStorageIntegrityError)):
        return ArtifactPublishError(str(error))
    # Existing Host retries publication/status server errors.
    return ArtifactPublishError(str(error), 500)


def verify_stored_object(storage_key: str, expected_size: int, expected_hash: str, *, durable=False) -> None:
    try:
        if not storage_key:
            raise ArtifactStorageError("artifact_storage_missing")
        verify_artifact_bytes(
            ArtifactLocator(ArtifactStorageBackend.LOCAL, storage_key), expected_size, expected_hash, durable=durable,
        )
    except ArtifactStorageError as error:
        raise ArtifactPublishError(str(error)) from error
