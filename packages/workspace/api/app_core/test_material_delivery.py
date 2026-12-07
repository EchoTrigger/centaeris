"""Read windows keep the original text and ranges across the wire budget."""

from django.test import SimpleTestCase

from . import material_delivery as delivery
from .material_contract import sha256_bytes
from .material_tool_catalog import VALIDATORS


class MaterialDeliveryTests(SimpleTestCase):
    def test_large_unicode_result_is_preserved_and_paged_without_gaps(self):
        content = ('界😀\\"\n' * 18000) + "last line"
        item = {"content": content, "inputRef": "asset", "displayName": "Document",
                "representationId": "representation", "citationAllowed": True,
                "locator": {"kind": "textSpan", "startByte": 0, "endByte": len(content.encode()),
                            "startLine": 1, "endLine": 18001, "pageStart": None, "pageEnd": None},
                "startLine": 1, "endLine": 18001, "totalLines": 18001, "nextOffset": None, "truncatedBy": None}
        window = {"item": item, "pageRanges": [], "specification": {}}
        offset, chunks = 0, []
        while offset is not None:
            page = delivery._read_window_page(window, "result_1", offset)
            self.assertTrue(delivery.fits_page(page))
            value, = page["items"]
            self.assertEqual(value["locator"]["startByte"], len("".join(chunks).encode()))
            self.assertEqual(value["evidenceSha256"], sha256_bytes(value["content"].encode()))
            chunks.append(value["content"])
            cursor = page["page"]["nextCursor"]
            if cursor:
                VALIDATORS["read_material"].validate({"cursor": cursor})
                ref, offset = delivery._read_signer().unsign_object(cursor)
                self.assertEqual(ref, "result_1")
            else:
                offset = None
        self.assertGreater(len(chunks), 1)
        self.assertEqual("".join(chunks), content)
        self.assertEqual(window["item"]["content"], content)

    def test_read_fragment_does_not_assign_an_empty_page_to_a_locator(self):
        content = "甲\n\n## Page 2\n\n\n\n## Page 3\n\n乙"
        raw = content.encode()
        empty_page_start = raw.index(b"## Page 2") + len(b"## Page 2\n\n")
        last_body_start = raw.index("乙".encode())
        item = {"content": content, "inputRef": "asset", "representationId": "representation",
                "citationAllowed": True, "nextOffset": None, "truncatedBy": None,
                "locator": {"kind": "textSpan", "startByte": 0, "endByte": len(raw),
                            "startLine": 1, "endLine": content.count("\n") + 1, "pageStart": 1, "pageEnd": 3}}
        window = {"item": item, "specification": {}, "pageRanges": [
            [0, len("甲".encode()), 1], [empty_page_start, empty_page_start, 2], [last_body_start, len(raw), 3],
        ]}
        offset = len("甲\n".encode())
        delivered, = delivery._read_window_page(window, "result_1", offset)["items"]
        self.assertEqual(delivered["content"].encode(), raw[offset:])
        self.assertEqual(delivered["evidenceSha256"], sha256_bytes(raw[offset:]))
        self.assertEqual((delivered["locator"]["pageStart"], delivered["locator"]["pageEnd"]), (3, 3))
