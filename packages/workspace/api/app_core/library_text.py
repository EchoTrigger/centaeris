"""Editable personal files retain their identity, original encoding and immutable revisions."""

import hashlib
import re
from pathlib import PurePosixPath

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction

from .library_notes import NoteSaveError, _receipt, _replay, _revision, request_digest, validate_save
from .models import LibraryNoteRevision, UserLibraryObject
from .note_content import content_source


_EXTENSIONS = {".txt", ".log", ".md", ".markdown", ".json", ".jsonl", ".yaml", ".yml", ".toml", ".ini"}
_MEDIA_TYPES = {
    "application/octet-stream", "text/plain", "text/markdown", "text/x-markdown", "text/x-log",
    "application/json", "text/json", "application/jsonl", "application/x-ndjson", "application/ndjson",
    "application/yaml", "application/x-yaml", "text/yaml", "text/x-yaml", "application/toml",
    "text/toml", "text/x-toml", "text/x-ini", "application/x-ini", "text/x-ini-file",
}
_BINARY = re.compile(r"[\x00-\x08\x0b\x0e-\x1f\x7f]")
_EOL = re.compile(r"\r\n?|\n")
_LIMIT = 1024 * 1024


def _file(owner, file_id, *, locked=False):
    files = UserLibraryObject.objects
    files = files.select_for_update() if locked else files.select_related("noteHead")
    try:
        item = files.get(pk=file_id, owner=owner, status="ready", purgedAt__isnull=True)
    except UserLibraryObject.DoesNotExist:
        raise NoteSaveError("library_object_not_found", 404) from None
    if (item.objectKind not in {"file", "savedArtifact"}
            or PurePosixPath(item.displayName).suffix.lower() not in _EXTENSIONS
            or item.contentType.partition(";")[0].strip().lower() not in _MEDIA_TYPES
            or item.sizeBytes is None or not 0 <= item.sizeBytes <= min(_LIMIT, settings.NOTE_MAX_BYTES)
            or item.contentGeneration < 1):
        raise NoteSaveError("library_text_unsupported", 415)
    return item


def _read(item):
    try:
        with content_source(item).open() as handle:
            body = handle.read(item.sizeBytes + 1)
    except (OSError, ValueError):
        raise NoteSaveError("library_text_unavailable") from None
    if len(body) != item.sizeBytes or "sha256:" + hashlib.sha256(body).hexdigest() != item.sha256:
        raise NoteSaveError("library_text_unavailable")
    try:
        original = body.decode("utf-8")
    except UnicodeDecodeError:
        raise NoteSaveError("library_text_unsupported", 415) from None
    if _BINARY.search(original) or original.removeprefix("\ufeff").startswith(("%PDF-", "\ufeff")):
        raise NoteSaveError("library_text_unsupported", 415)
    return original


def read_text(owner, file_id):
    item = _file(owner, file_id)
    original = _read(item)
    return item, _EOL.sub("\n", original.removeprefix("\ufeff"))


def _restore_format(original, text):
    bom = "\ufeff" if original.startswith("\ufeff") else ""
    # Preserve each existing line terminator and use the first for added lines.
    endings = _EOL.findall(original)
    if not endings:
        return bom + text
    if len(set(endings)) == 1:
        return bom + text.replace("\n", endings[0])
    parts = text.split("\n")
    return bom + "".join(line + (endings[i] if i < len(endings) else endings[0])
                         for i, line in enumerate(parts[:-1])) + parts[-1]


def _identity(item):
    return (item.contentGeneration, item.sha256, item.sizeBytes, item.storageKey, item.noteHead_id,
            item.displayName, item.contentType, item.objectKind, item.deletionGeneration)


def save_text(owner, file_id, *, save_id, base_generation, text):
    if (type(base_generation) is not int or base_generation < 1 or "\r" in text
            or text.startswith(("%PDF-", "\ufeff")) or _BINARY.search(text)):
        raise NoteSaveError("library_text_request_invalid", 400)
    validate_save(save_id, "text", text)
    digest = request_digest("updateFile", file_id, {"baseGeneration": base_generation, "text": text})
    captured = _file(owner, file_id)
    original = _read(captured)
    formatted = _restore_format(original, text)
    body = formatted.encode("utf-8")
    with transaction.atomic():
        get_user_model().objects.select_for_update().get(pk=owner.pk)
        item = _file(owner, file_id, locked=True)
        replay = _replay(owner, save_id, digest, object_kind=item.objectKind)
        if replay is not None:
            return replay
        if item.contentGeneration != base_generation or _identity(captured) != _identity(item):
            raise NoteSaveError("note_generation_conflict")
        if len(body) > min(_LIMIT, settings.NOTE_MAX_BYTES):
            raise NoteSaveError("note_body_too_large", 413)
        if formatted != original:
            if not item.noteHead_id:
                LibraryNoteRevision.objects.create(
                    note=item, generation=item.contentGeneration, displayName=item.displayName,
                    markdown=original, sha256=item.sha256, sizeBytes=item.sizeBytes, createdBy=owner,
                )
            _revision(item, item.displayName, formatted, body, owner, item.contentGeneration + 1)
        return _receipt(owner, item, save_id, digest)
