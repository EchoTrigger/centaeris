from datetime import timedelta
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.utils import timezone

from .assets import store_upload
from .models import Source, SourceObject, SourceObjectRevision, StorageCleanupRetry, Workspace
from .source_word_upload_cleanup import collect_source_word_uploads, reserve_source_word_keys


class SourceWordUploadCleanupTests(TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(override_settings(MEDIA_ROOT=directory))
        self.now = timezone.now()

    def stage(self, *keys):
        reserve_source_word_keys(keys)
        for key in keys:
            self.assertEqual(default_storage.save(key, ContentFile(b"local synthetic input")), key)

    def test_exact_key_recovery_reclaims_an_abandoned_import_after_its_cutoff(self):
        key = "workspaces/test/sources/test/unpublished/word.docx"
        self.stage(key)
        self.assertEqual(collect_source_word_uploads(self.now, False), (0, 0, 0))
        cutoff = self.now + timedelta(seconds=5)
        self.assertEqual(collect_source_word_uploads(cutoff, True), (1, 0, 0))
        self.assertTrue(default_storage.exists(key))
        self.assertEqual(collect_source_word_uploads(cutoff, False), (0, 1, 0))
        self.assertFalse(default_storage.exists(key))
        self.assertFalse(StorageCleanupRetry.objects.filter(storageKey=key).exists())

    def test_gc_protects_current_and_retained_word_originals(self):
        key = "workspaces/test/sources/test/current/word.docx"
        archived = "workspaces/test/sources/test/retained/word.docx"
        self.stage(key, archived)
        user = User.objects.create_user(username="source-word-cleanup")
        workspace = Workspace.objects.create(name="Word cleanup", createdBy=user)
        source = Source.objects.create(workspace=workspace, sourceType="fileTree", name="Word", createdBy=user)
        item = SourceObject.objects.create(workspace=workspace, source=source, objectType="file",
            displayPath="word.docx", displayName="word.docx", storageKey=key, sourceVersion="two")
        SourceObjectRevision.objects.create(sourceObject=item, contentGeneration=1, storageKey=archived,
            sha256="sha256:" + "a" * 64, sizeBytes=21, displayName="word.docx",
            contentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            sourceVersion="one")

        self.assertEqual(collect_source_word_uploads(self.now + timedelta(seconds=5), False), (0, 0, 0))
        self.assertTrue(default_storage.exists(key))
        self.assertTrue(default_storage.exists(archived))

    def test_exact_upload_key_collision_never_removes_existing_bytes(self):
        key = "workspaces/test/sources/test/existing/word.docx"
        default_storage.save(key, ContentFile(b"original"))
        with self.assertRaisesRegex(RuntimeError, "upload_storage_key_exists"):
            store_upload(SimpleUploadedFile("word.docx", b"replacement"), "unused", storage_key=key)
        with default_storage.open(key, "rb") as preserved:
            self.assertEqual(preserved.read(), b"original")

    def test_storage_rename_removes_only_the_new_file(self):
        key = "workspaces/test/sources/test/existing/word.docx"
        alternative = "workspaces/test/sources/test/existing/word_other.docx"
        default_storage.save(key, ContentFile(b"original"))
        save, exists = default_storage.save, default_storage.exists

        def save_with_another_name(_name, content):
            return save(alternative, content)

        with patch.object(default_storage, "save", side_effect=save_with_another_name), \
                patch.object(default_storage, "exists", side_effect=lambda name: name != key and exists(name)):
            with self.assertRaisesRegex(RuntimeError, "upload_storage_key_changed"):
                store_upload(SimpleUploadedFile("word.docx", b"replacement"), "unused", storage_key=key)
        with default_storage.open(key, "rb") as preserved:
            self.assertEqual(preserved.read(), b"original")
        self.assertFalse(default_storage.exists(alternative))
