from concurrent.futures import ThreadPoolExecutor
from io import BytesIO, StringIO
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import patch

from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connections, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase

from .material_block_index import BLOCK_BYTES, backfill_representation, index_verified_text
from .material_contract import KnowledgeError, sha256_bytes
from .migration_testing import isolated_migration_database
from .models import CanonicalTextBlock, CanonicalTextIndex, DerivedRepresentation, ProcessingSpecification


# A split UTF-8 scalar and an LF at an exact block boundary.
CONTENT = b"\n" + b"x" * (BLOCK_BYTES - 3) + "书".encode() + b"\n" * (BLOCK_BYTES - 1) + b"tail"


def publish(key="one", content=CONTENT, spec_model=ProcessingSpecification, rep_model=DerivedRepresentation):
    spec, _ = spec_model.objects.get_or_create(specDigest=sha256_bytes(b"spec"), defaults={"payload": {}})
    return rep_model.objects.create(
        representationId=key, ownerKind="sourceObject", ownerId=key, ownerContentGeneration=1,
        ownerSha256=sha256_bytes(content), processingSpecification_id=spec.pk, pageCount=1,
        canonicalTextKey=f"knowledge/{key}/canonical.md", canonicalTextSizeBytes=len(content),
        canonicalTextSha256=sha256_bytes(content), manifest={"pages": [{
            "canonicalStartByte": 0, "canonicalEndByte": len(content),
            "canonicalStartLine": 1, "canonicalEndLine": 1 + content.count(b"\n"),
            "pageText": {"page": 1, "route": "nativeText"},
        }]},
    )


def run_backfill(*args):
    out = StringIO()
    call_command("backfill_material_blocks", *args, stdout=out, stderr=StringIO())
    return out.getvalue()


class CanonicalTextBlockTests(TestCase):
    def setUp(self):
        self.enterContext(self.settings(MEDIA_ROOT=self.enterContext(TemporaryDirectory())))

    def test_verified_ranges_are_idempotent_and_cascade(self):
        rep = publish()
        self.assertEqual(index_verified_text(rep, CONTENT), 3)
        self.assertEqual(index_verified_text(rep, CONTENT), 0)
        self.assertEqual(list(rep.canonicalBlocks.order_by("ordinal").values_list(
            "ordinal", "precedingLines", "blockSha256", "canonicalSha256", "canonicalSizeBytes",
        )), [
            (i, prefix, sha256_bytes(CONTENT[i * BLOCK_BYTES:(i + 1) * BLOCK_BYTES]),
             sha256_bytes(CONTENT), len(CONTENT)) for i, prefix in enumerate((0, 1, BLOCK_BYTES))
        ])
        self.assertEqual(rep.canonicalIndex.blockFirstLines, [0, 2, BLOCK_BYTES])
        self.assertEqual(rep.canonicalIndex.lineCount, BLOCK_BYTES + 1)
        self.assertEqual(rep.canonicalIndex.pages, [[0, len(CONTENT), 1, "nativeText", 1, BLOCK_BYTES + 1]])
        rep.delete()
        self.assertFalse(CanonicalTextIndex.objects.exists())
        self.assertFalse(CanonicalTextBlock.objects.exists())

    def test_index_publication_checks_authoritative_page_bounds_and_retries(self):
        rep = publish()
        pages = rep.manifest["pages"]
        pages[0]["canonicalEndByte"] += 1
        rep.save(update_fields=["manifest"])
        with self.assertRaisesRegex(KnowledgeError, "knowledge_manifest_page_invalid"):
            index_verified_text(rep, CONTENT)
        self.assertFalse(CanonicalTextIndex.objects.exists())
        self.assertFalse(CanonicalTextBlock.objects.exists())
        pages[0]["canonicalEndByte"] -= 1
        rep.save(update_fields=["manifest"])
        index_verified_text(rep, CONTENT)
        CanonicalTextIndex.objects.filter(pk=rep.pk).update(lineCount=1)
        with self.assertRaisesRegex(KnowledgeError, "knowledge_block_index_mismatch"):
            index_verified_text(rep, CONTENT)

    def test_publication_rolls_back_with_its_owner(self):
        with self.assertRaisesRegex(RuntimeError, "aborted"), transaction.atomic():
            index_verified_text(publish(), CONTENT)
            raise RuntimeError("aborted")
        self.assertFalse(CanonicalTextBlock.objects.exists())
        self.assertFalse(DerivedRepresentation.objects.exists())

    def test_invalid_bytes_and_stale_owner_cannot_publish(self):
        rep = publish()
        for content in (CONTENT[:-1], CONTENT + b"!", b"!" + CONTENT[1:]):
            with self.assertRaisesRegex(KnowledgeError, "knowledge_storage_integrity_mismatch"):
                index_verified_text(rep, content)
        DerivedRepresentation.objects.filter(pk=rep.pk).update(canonicalTextSha256=sha256_bytes(b"other"))
        with self.assertRaisesRegex(KnowledgeError, "knowledge_representation_identity_conflict"):
            index_verified_text(rep, CONTENT)
        self.assertFalse(CanonicalTextBlock.objects.exists())

    def test_backfill_streams_in_bounded_reads(self):
        rep = publish()
        source = BytesIO(CONTENT)
        with patch.object(default_storage, "open", return_value=source), patch.object(
            source, "read", wraps=source.read,
        ) as read:
            self.assertEqual(backfill_representation(rep), 3)
            self.assertTrue(all(0 < call.args[0] <= BLOCK_BYTES for call in read.call_args_list))

    def test_backfill_retries_and_rejects_conflicting_metadata(self):
        first = publish("a", b"text")
        second = publish("b")
        default_storage.save(first.canonicalTextKey, ContentFile(b"text"))
        with self.assertRaises(CommandError):
            run_backfill("--limit", "0")
        self.assertIn("blocks=1 failed=0", run_backfill("--limit", "1"))
        with self.assertRaises(CommandError):
            run_backfill()
        default_storage.save(second.canonicalTextKey, ContentFile(b"!" + CONTENT[1:]))
        with self.assertRaises(CommandError):
            run_backfill()
        self.assertTrue(first.canonicalBlocks.exists())
        self.assertFalse(second.canonicalBlocks.exists())
        default_storage.delete(second.canonicalTextKey)
        default_storage.save(second.canonicalTextKey, ContentFile(CONTENT))
        self.assertIn("blocks=3 failed=0", run_backfill())
        self.assertIn("blocks=0 failed=0", run_backfill())
        second.canonicalBlocks.filter(ordinal=1).update(blockSha256=sha256_bytes(b"bad"))
        with self.assertRaises(CommandError):
            run_backfill("--representation-id", "b")
        second.canonicalBlocks.filter(ordinal=1).delete()
        with self.assertRaises(CommandError):
            run_backfill()
        self.assertEqual(second.canonicalBlocks.count(), 2)


class BlockIndexMigrationTests(TransactionTestCase):
    serialized_rollback = True

    def test_upgrade_requires_verified_backfill_and_leaves_original_intact(self):
        previous = [("app_core", "0083_delegated_tool_origins")]
        target = [("app_core", "0085_canonical_text_index")]
        with TemporaryDirectory() as media, self.settings(MEDIA_ROOT=media), isolated_migration_database(
            previous, route_current_models=True,
        ) as database:
            historical = MigrationExecutor(database).loader.project_state(previous).apps
            rep = publish(spec_model=historical.get_model("app_core", "ProcessingSpecification"),
                          rep_model=historical.get_model("app_core", "DerivedRepresentation"))
            default_storage.save(rep.canonicalTextKey, ContentFile(CONTENT))
            MigrationExecutor(database).migrate(target)
            self.assertFalse(CanonicalTextBlock.objects.exists())
            self.assertIn("blocks=3 failed=0", run_backfill())
            self.assertIn("blocks=0 failed=0", run_backfill())
            self.assertEqual(CanonicalTextBlock.objects.count(), 3)
            with default_storage.open(rep.canonicalTextKey, "rb") as source:
                self.assertEqual(source.read(), CONTENT)
        self.assertNotIn(database.alias, connections)

    def test_upgrade_preserves_existing_blocks_and_verifies_original_before_indexing(self):
        previous = [("app_core", "0084_canonical_text_blocks")]
        target = [("app_core", "0085_canonical_text_index")]
        with TemporaryDirectory() as media, self.settings(MEDIA_ROOT=media), isolated_migration_database(
            previous, route_current_models=True,
        ) as database:
            historical = MigrationExecutor(database).loader.project_state(previous).apps
            rep = publish(spec_model=historical.get_model("app_core", "ProcessingSpecification"),
                          rep_model=historical.get_model("app_core", "DerivedRepresentation"))
            block_model = historical.get_model("app_core", "CanonicalTextBlock")
            ids = []
            for ordinal, preceding in enumerate((0, 1, BLOCK_BYTES)):
                chunk = CONTENT[ordinal * BLOCK_BYTES:(ordinal + 1) * BLOCK_BYTES]
                ids.append(block_model.objects.create(
                    representation=rep, ordinal=ordinal, precedingLines=preceding,
                    blockSha256=sha256_bytes(chunk), canonicalSha256=rep.canonicalTextSha256,
                    canonicalSizeBytes=len(CONTENT),
                ).pk)
            MigrationExecutor(database).migrate(target)
            default_storage.save(rep.canonicalTextKey, ContentFile(b"!" + CONTENT[1:]))
            with self.assertRaises(CommandError):
                run_backfill()
            self.assertFalse(CanonicalTextIndex.objects.exists())
            default_storage.delete(rep.canonicalTextKey)
            default_storage.save(rep.canonicalTextKey, ContentFile(CONTENT))
            self.assertIn("blocks=0 failed=0", run_backfill())
            index = CanonicalTextIndex.objects.get(pk=rep.pk)
            self.assertEqual(index.lineCount, BLOCK_BYTES + 1)
            self.assertEqual(index.pages, [[0, len(CONTENT), 1, "nativeText", 1, BLOCK_BYTES + 1]])
            self.assertEqual(list(CanonicalTextBlock.objects.order_by("ordinal").values_list("pk", flat=True)), ids)
            with patch.object(default_storage, "open", side_effect=AssertionError("already indexed")):
                self.assertIn("blocks=0 failed=0", run_backfill())
        self.assertNotIn(database.alias, connections)

    def test_parallel_retries_publish_one_complete_index(self):
        rep = publish()
        start = Barrier(2)

        def worker():
            try:
                start.wait(timeout=10)
                return index_verified_text(rep, CONTENT)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            tasks = [pool.submit(worker) for _ in range(2)]
            self.assertCountEqual([task.result(timeout=15) for task in tasks], [0, 3])
        self.assertEqual(rep.canonicalBlocks.count(), 3)
        self.assertEqual(CanonicalTextIndex.objects.count(), 1)
