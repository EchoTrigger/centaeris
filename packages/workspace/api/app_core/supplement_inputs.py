"""Admit only the session links selected for a running turn."""

import hashlib
import json
from io import BytesIO
from tempfile import TemporaryFile

from django.db import connection

from .assets import DeferredInputResolutionError, declared_input_for_link, resolved_link_version
from .model_adapter.images import MODEL_INPUT_IMAGE_MAX_BYTES, validate_image_bytes
from .models import SessionAssetLink
from .note_content import content_source
from .runtime_contract import validate_declared_input


def _checked_links(run, refs):
    links = SessionAssetLink.objects.select_related(
        "sourceObject__source", "userLibraryObject__noteHead", "artifact",
    ).filter(
        workspace_id=run.workspace_id, session_id=run.session_id, attachedBy_id=run.user_id,
        session__owner_id=run.user_id, session__status="active", session__purpose="interactive",
        session__owner__is_active=True, session__purgeRequestedAt__isnull=True, session__archivedAt__isnull=True,
    ).in_bulk(refs)
    if len(links) != len(refs):
        raise DeferredInputResolutionError("asset_unavailable")
    for ref in refs:
        link = links[ref]
        _, version = resolved_link_version(run, link, "")
        yield link, version


def verified_copy(source, size, sha256):
    """Return the bytes checked here, never a reopened storage key."""
    spool = BytesIO() if size <= 1024 * 1024 else TemporaryFile()
    try:
        digest = hashlib.sha256()
        with source.open() as stream:
            while chunk := stream.read(256 * 1024):
                if spool.tell() + len(chunk) > size:
                    raise DeferredInputResolutionError("stale_generation")
                digest.update(chunk)
                spool.write(chunk)
        if spool.tell() != size or "sha256:" + digest.hexdigest() != sha256:
            raise DeferredInputResolutionError("stale_generation")
        spool.seek(0)
        return spool
    except BaseException:
        spool.close()
        raise


def validate_attachment_only_images(run):
    from .deferred_input import input_storage_batch

    authorization = run.authorization
    selected = set(authorization.payload["messageAssetRefs"])
    resolve = input_storage_batch(run, authorization.digest)
    for item in authorization.payload["assetRefs"]:
        if item["inputRef"] not in selected or not item["contentType"].startswith("image/"):
            continue
        if item["sizeBytes"] > MODEL_INPUT_IMAGE_MAX_BYTES:
            raise DeferredInputResolutionError("attachment_too_large")
        _, source = resolve(item["inputRef"])
        with verified_copy(source, item["sizeBytes"], item["inputIdentity"]["sha256"]) as verified:
            validate_image_bytes(verified.read(), item["contentType"])


def capture_supplement_inputs(run, refs):
    if not refs:
        return []
    initial = {item["inputRef"]: item for item in run.authorization.payload["assetRefs"]}
    declarations = []
    for link, version in _checked_links(run, refs):
        item = declared_input_for_link(link)
        validate_declared_input(item)
        if link.pk in initial and item != initial[link.pk]:
            raise DeferredInputResolutionError("stale_generation")
        image = item["contentType"].startswith("image/")
        if image and item["sizeBytes"] > MODEL_INPUT_IMAGE_MAX_BYTES:
            raise DeferredInputResolutionError("attachment_too_large")
        source = content_source(version)
        with verified_copy(source, item["sizeBytes"], item["inputIdentity"]["sha256"]) as verified:
            if image:
                validate_image_bytes(verified.read(), item["contentType"])
        declarations.append(item)
    # Storage I/O can outlast a grant or a revision.
    if [declared_input_for_link(link) for link, _ in _checked_links(run, refs)] != declarations:
        raise DeferredInputResolutionError("stale_generation")
    return declarations


def admitted_supplement_input(run, ref, digest):
    if (run.session.purpose != "interactive" or run.session.status != "active"
            or run.session.archivedAt or run.session.purgeRequestedAt or not run.user.is_active
            or run.session.owner_id != run.user_id or run.status not in {"queued", "running"}):
        raise DeferredInputResolutionError("access_revoked")
    if run.allocation_state == "neverAllocated":
        if digest != run.authorization.digest:
            raise DeferredInputResolutionError("access_revoked")
        for entry in run.events.filter(payload__type="workspace_supplement").order_by("sequence"):
            for item in entry.payload["payload"]["attachments"]:
                if item["inputRef"] == ref:
                    validate_declared_input(item)
                    return item
        raise DeferredInputResolutionError("asset_unavailable")
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT i.declared_json FROM runtime.runtime_turn_supplement_inputs i "
            "JOIN runtime.runtime_turn_supplement_queues q USING (agent_run_id) "
            "WHERE i.agent_run_id=%s AND i.input_ref=%s AND q.session_id=%s AND q.authorization_digest=%s",
            [run.pk, ref, run.session_id, digest],
        )
        row = cursor.fetchone()
    if not row:
        raise DeferredInputResolutionError("asset_unavailable")
    declared = json.loads(row[0])
    validate_declared_input(declared)
    if declared["inputRef"] != ref:
        raise DeferredInputResolutionError("stale_generation")
    return declared
