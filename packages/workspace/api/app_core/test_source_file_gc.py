from datetime import timedelta
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.storage import default_storage
from django.test import TestCase, override_settings
from django.utils import timezone

from .assets import register_derived_resource, store_bytes
from .deleted_resource_gc import collect_deleted_resource_gc, expire_trash
from .material_identity import processing_spec_digest
from .models import (
    DerivedRepresentation, DerivedResource, KnowledgeSegment, KnowledgeSegmentTerms,
    ProcessingSpecification, Source, SourceObject, Workspace,
)
from .material_test_support import processing_specification
from .trash_retention import trash_cutoff


class SourceFileGcTests(TestCase):
    def setUp(self):
        root = self.enterContext(TemporaryDirectory(prefix="source-file-gc-"))
        self.enterContext(override_settings(MEDIA_ROOT=root))
        owner = get_user_model().objects.create_user(username="gc-source-owner")
        workspace = Workspace.objects.create(name="GC", createdBy=owner)
        self.source = Source.objects.create(
            workspace=workspace, name="Files", sourceType="fileTree", createdBy=owner, status="ready",
        )
        self.now = timezone.now()
        self.cutoff = trash_cutoff(self.now)

    def file(self, name="report.txt"):
        metadata = store_bytes(b"original", "sources", name, "text/plain")
        metadata.pop("safeFilename")
        return self.source.sourceObjects.create(
            workspace=self.source.workspace, objectType="file", displayPath=name,
            sourceVersion=metadata["sha256"], status="ready", **metadata,
        )

    def trash(self, item, when):
        item.deletedFromStatus = item.status
        item.status = "deleted"
        item.deletedAt = when
        item.deletionGeneration += 1
        item.save()

    def test_expiration_reclaims_original_revision_and_indexes_once_without_touching_replacement(self):
        item = self.file()
        old = store_bytes(b"older", "sources", item.displayName, item.contentType)
        old.pop("safeFilename")
        item.revisions.create(contentGeneration=1, sourceVersion=old["sha256"], **old)
        item.contentGeneration = 2
        item.save()
        canonical = store_bytes(b"indexed", "derived", "canonical.md", "text/markdown")
        key = canonical["storageKey"]
        register_derived_resource(item, "storageObject", key)
        spec = processing_specification()
        representation = DerivedRepresentation.objects.create(
            representationId="rep-gc", ownerKind="sourceObject", ownerId=item.pk,
            ownerContentGeneration=item.contentGeneration, ownerSha256=item.sha256,
            processingSpecification=ProcessingSpecification.objects.create(
                specDigest=processing_spec_digest(spec), payload=spec,
            ),
            pageCount=1, canonicalTextKey=key, canonicalTextSizeBytes=canonical["sizeBytes"],
            canonicalTextSha256=canonical["sha256"], manifest={"pages": []},
        )
        segment = representation.segments.create(
            segmentId="segment-gc", ordinal=0, boundedText="indexed", textSha256=canonical["sha256"], locator={},
        )
        terms = segment.termIndexes.create(
            version="gc", textSha256=canonical["sha256"], length=1, frequencies={"indexed": 1},
        )
        self.trash(item, self.cutoff)
        replacement = self.file()
        expire_trash(self.cutoff - timedelta(microseconds=1), False)
        expire_trash(self.cutoff, True)
        item.refresh_from_db()
        self.assertIsNone(item.purgedAt)
        self.assertEqual(DerivedResource.objects.get(ownerId=item.pk).state, "active")
        self.assertFalse(collect_deleted_resource_gc(self.now, False).cleaned)

        expire_trash(self.cutoff, False)
        item.refresh_from_db()
        self.assertIsNotNone(item.purgedAt)
        self.assertEqual(item.deletionGeneration, 1)
        keys = {item.storageKey, old["storageKey"], key}
        report = collect_deleted_resource_gc(self.cutoff, False)
        self.assertCountEqual([entry.resourceKey for entry in report.cleaned], keys)
        self.assertFalse(any(default_storage.exists(path) for path in keys))
        self.assertFalse(DerivedRepresentation.objects.filter(pk=representation.pk).exists())
        self.assertFalse(KnowledgeSegment.objects.filter(pk=segment.pk).exists())
        self.assertFalse(KnowledgeSegmentTerms.objects.filter(pk=terms.pk).exists())
        self.assertTrue(default_storage.exists(replacement.storageKey))
        expire_trash(self.cutoff, False)
        self.assertFalse(collect_deleted_resource_gc(self.now, False).cleaned)
        self.assertEqual(DerivedResource.objects.filter(ownerId=item.pk, state="cleaned").count(), 3)

    def test_forced_source_purge_also_finds_a_source_with_only_trashed_files(self):
        item = self.file()
        self.trash(item, self.now)
        Source.objects.filter(pk=self.source.pk).update(
            status="deleted", deletedFromStatus="ready", deletedAt=self.now, purgedAt=self.now,
        )
        expire_trash(self.cutoff, False)
        item.refresh_from_db()
        self.assertIsNotNone(item.purgedAt)
        self.assertEqual(item.deletionGeneration, 1)
        self.assertEqual(len(collect_deleted_resource_gc(self.cutoff, False).cleaned), 1)
        self.assertFalse(default_storage.exists(item.storageKey))

    def test_restore_and_new_deletion_after_scan_are_rechecked_under_source_lock(self):
        restored = self.file()
        recent = self.file("recent.txt")
        self.trash(restored, self.cutoff)
        self.trash(recent, self.cutoff)
        select_for_update = Source.objects.select_for_update

        def after_scan():
            SourceObject.objects.filter(pk=restored.pk).update(status="ready", deletedAt=None, deletedFromStatus="")
            SourceObject.objects.filter(pk=recent.pk).update(deletedAt=self.now, deletionGeneration=2)
            return select_for_update()

        with patch.object(Source.objects, "select_for_update", side_effect=after_scan):
            expire_trash(self.cutoff, False)
        restored.refresh_from_db()
        recent.refresh_from_db()
        self.assertEqual(restored.status, "ready")
        self.assertEqual(recent.deletionGeneration, 2)
        self.assertIsNone(recent.purgedAt)
        self.assertFalse(collect_deleted_resource_gc(self.now, False).cleaned)
        self.assertTrue(default_storage.exists(restored.storageKey))
        self.assertTrue(default_storage.exists(recent.storageKey))

    def test_legacy_final_deletion_is_still_collectible(self):
        item = self.file()
        item.status, item.deletedAt, item.deletionGeneration = "deleted", self.now, 1
        item.save()
        register_derived_resource(item, "storageObject", item.storageKey)
        expire_trash(self.cutoff, False)
        self.assertEqual(len(collect_deleted_resource_gc(self.now, False).cleaned), 1)
        self.assertFalse(default_storage.exists(item.storageKey))
