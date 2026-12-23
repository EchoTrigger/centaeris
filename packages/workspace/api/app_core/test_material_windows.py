from contextlib import contextmanager
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.test import TestCase

from .material_block_index import BLOCK_BYTES, index_verified_text
from .material_contract import KnowledgeError, MAX_READ_BYTES
from .material_reads import read_bound_window
from .test_material_block_index import publish


class MaterialWindowTests(TestCase):
    def setUp(self):
        self.enterContext(self.settings(MEDIA_ROOT=self.enterContext(TemporaryDirectory())))
        self.bound = SimpleNamespace(
            input_identity={"generation": 3},
            resolved={"virtualPath": "doc", "inputRef": "input", "displayName": "doc",
                      "objectRef": "source", "ownerKind": "sourceObject", "evidenceKind": "workspaceSource",
                      "sha256": "sha256:" + "a" * 64, "citationAllowed": True},
        )
        self.access = SimpleNamespace(processing_specification={})

    def publish(self, raw, key="one"):
        self.rep = publish(key=key, content=raw)
        default_storage.save(self.rep.canonicalTextKey, ContentFile(raw))
        index_verified_text(self.rep, raw)

    def read(self, offset, limit):
        return read_bound_window(self.access, self.bound, self.rep, offset, limit)["item"]

    def test_small_range_large_documents(self):
        original = default_storage.open
        reads = []

        @contextmanager
        def observed_open(*args, **kwargs):
            with original(*args, **kwargs) as stream:
                def observed_read(*args, **kwargs):
                    data = stream.read(*args, **kwargs)
                    reads.append(len(data))
                    return data

                yield SimpleNamespace(read=observed_read, seek=stream.seek, size=stream.size)

        line = b"x" * 1023 + b"\n"
        for mib in (1, 10, 50):
            with self.subTest(mib=mib):
                self.publish(line * (1024 * mib), str(mib))
                reads.clear()
                with patch.object(default_storage, "open", side_effect=observed_open):
                    result = self.read(128, 3)
                self.assertEqual(result["content"], (line * 3).decode())
                self.assertEqual(result["totalLines"], 1024 * mib)
                self.assertEqual(result["locator"]["startByte"], len(line) * 128)
                self.assertEqual(reads, [BLOCK_BYTES])
                self.assertEqual(result["locator"]["pageStart"], 1)

    def test_split_utf8_and_line_boundary(self):
        prefix = b"x" * (BLOCK_BYTES - 3) + b"\n"
        value = "甲😀\n"
        self.publish(prefix + value.encode() + b"last")
        item = self.read(1, 1)
        self.assertEqual(item["content"], value)
        self.assertEqual(item["locator"]["startByte"], len(prefix))
        self.assertEqual(item["locator"]["endByte"], len(prefix) + len(value.encode()))
        self.assertEqual(item["totalLines"], 3)
        self.assertEqual(self.read(3, 1)["content"], "")
        with self.assertRaisesRegex(KnowledgeError, "knowledge_read_offset_exceeds_content"):
            self.read(4, 1)

    def test_long_line_and_exact_lf_boundary(self):
        prefix = b"x" * (BLOCK_BYTES - 1) + b"\n"
        self.publish(prefix + "界".encode() * BLOCK_BYTES + b"\nlast\n")
        item = self.read(1, 1)
        self.assertEqual(item["locator"]["startByte"], BLOCK_BYTES)
        self.assertLessEqual(len(item["content"].encode()), MAX_READ_BYTES)
        self.assertEqual(item["truncatedBy"], "bytes")
        self.assertEqual(self.read(2, 1)["content"], "last\n")
        self.assertEqual(self.read(3, 1)["content"], "")

    def test_missing_or_stale_index_cannot_return_a_window(self):
        self.publish(b"value")
        self.rep.canonicalIndex.delete()
        self.rep.refresh_from_db()
        with self.assertRaisesRegex(KnowledgeError, "knowledge_storage_integrity_mismatch"):
            self.read(0, 1)
        self.publish(b"value", "stale")
        self.rep.canonicalTextSha256 = "sha256:" + "0" * 64
        with self.assertRaisesRegex(KnowledgeError, "knowledge_storage_integrity_mismatch"):
            self.read(1, 1)

    def test_missing_or_corrupt_blocks_do_not_fall_back_to_full_reads(self):
        self.publish(b"value\n" * BLOCK_BYTES)
        self.rep.canonicalBlocks.filter(ordinal=0).update(blockSha256="bad")
        with self.assertRaisesRegex(KnowledgeError, "knowledge_storage_integrity_mismatch"):
            self.read(0, 1)
        self.rep.canonicalBlocks.filter(ordinal=0).delete()
        with self.assertRaisesRegex(KnowledgeError, "knowledge_storage_integrity_mismatch"):
            self.read(0, 1)
