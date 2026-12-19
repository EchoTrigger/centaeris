import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import document_processor as processor
import docx_content


W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
INTRO = "Travel policy for the whole department."
MISSING = "".join(f"Article {i} allows travel for 80 units per day." for i in range(50))


def paragraph(text):
    return f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>"


def table(rows, floating=False):
    props = '<w:tblPr><w:tblpPr w:tblpX="100"/></w:tblPr>' if floating else ""
    content = "".join("<w:tr>" + "".join(f"<w:tc>{cell}</w:tc>" for cell in row) + "</w:tr>" for row in rows)
    return f"<w:tbl>{props}{content}</w:tbl>"


class DocxContentTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / "source"
        self.output = self.root / "out"
        self.request = self.root / "request.json"
        self.request.write_text(json.dumps({
            "schema": "knowledge.processing.request.v1", "inputPath": str(self.source),
            "outputDirectory": str(self.output), "displayName": "policy.docx", "contentType": "",
        }), encoding="utf-8")

    def run_conversion(self, body, *versions):
        with zipfile.ZipFile(self.source, "w") as source:
            source.writestr("word/document.xml", f'<w:document xmlns:w="{W}"><w:body>{body}</w:body></w:document>')
            source.writestr("word/media/sample.png", b"image")
        original = self.source.read_bytes()
        calls = []

        def convert(path, root):
            with zipfile.ZipFile(path) as source:
                self.assertEqual(source.read("word/media/sample.png"), b"image")
                calls.append(source.read("word/document.xml"))
            pdf = root / "out.pdf"
            pdf.write_text(versions[len(calls) - 1], encoding="utf-8")
            return pdf

        def pages(pdf):
            text = pdf.read_text(encoding="utf-8")
            for number, page in enumerate(text.split("\f"), 1):
                yield processor.page_text(number, "pdfNative", 100, 100, page,
                                          [{"text": page, "bbox": [0, 0, 10000, 10000]}])

        with patch.object(processor, "convert_office", convert), patch.object(processor, "process_pdf", pages):
            processor.process(self.request)
        self.assertEqual(self.source.read_bytes(), original)
        return calls

    def test_missing_floating_tables_recovered_once_before_commit(self):
        nested = table([[table([[paragraph(MISSING)]], True)]], True)
        restored = INTRO + "\n" + MISSING
        first, retry = self.run_conversion(paragraph(INTRO) + nested, INTRO, restored)
        self.assertEqual(first.count(b"tblpPr"), 2)
        self.assertNotIn(b"tblpPr", retry)
        self.assertEqual((self.output / "preview.pdf").read_text(encoding="utf-8"), restored)
        self.assertIn(restored, (self.output / "canonical.md").read_text(encoding="utf-8"))

    def test_unrecovered_loss_does_not_publish_any_output(self):
        for floating in (True, False):
            with self.subTest(floating=floating), self.assertRaisesRegex(processor.ProcessingError, "coverage"):
                self.run_conversion(table([[paragraph(MISSING)]], floating), *([INTRO] * (2 if floating else 1)))
            self.assertEqual(list(self.output.iterdir()), [])

    def test_deleted_and_hidden_runs_are_not_evidence(self):
        hidden = f"<w:p><w:r><w:rPr><w:vanish/></w:rPr><w:t>{MISSING}</w:t></w:r></w:p>"
        body = paragraph(INTRO) + hidden + f"<w:del>{paragraph(MISSING)}</w:del>"
        self.assertEqual(len(self.run_conversion(body, INTRO)), 1)
        self.assertNotIn("Article", (self.output / "canonical.md").read_text(encoding="utf-8"))

    def test_oversized_xml_and_doctype_rejected_before_conversion(self):
        with patch.object(docx_content, "MAX_XML_BYTES", 512), patch.object(processor, "convert_office") as convert:
            for raw in ('<!DOCTYPE root [<!ENTITY foo "bad">]><root>&foo;</root>', "<root>" + "X" * 600 + "</root>"):
                with self.subTest(length=len(raw)), zipfile.ZipFile(self.source, "w") as source:
                    source.writestr("word/document.xml", raw)
                with self.assertRaisesRegex(processor.ProcessingError, "inspected"):
                    processor.process(self.request)
            convert.assert_not_called()

    def test_short_table_inside_page_preserves_other_lines(self):
        rows = [[paragraph(v) for v in row] for row in [["甲", "乙"], ["1", "2"]]]
        self.run_conversion(table(rows), "Before\n甲 乙\n1 2\nAfter")
        body = json.loads((self.output / "manifest.json").read_bytes())["pages"][0]["pageText"]["text"]
        self.assertEqual(body, "Before\n| 甲 | 乙 |\n| --- | --- |\n| 1 | 2 |\nAfter")

    def test_single_anchor_loss_does_not_force_repair(self):
        self.assertEqual(len(self.run_conversion(table([[paragraph(INTRO)]], True), INTRO[4:])), 1)

    def test_missing_short_cells_recovered_without_treating_page_numbers_as_loss(self):
        rows = [[str(i), "80元"] for i in range(100)]
        source = table([[paragraph(v) for v in row] for row in rows], True)
        rendered = ["   ".join(row) for row in rows]
        text = INTRO + "\n" + "\n".join(rendered[:50]) + "\n- 1 -\f" + "\n".join(rendered[50:])
        self.assertEqual(len(self.run_conversion(paragraph(INTRO) + source, INTRO, text)), 2)
        self.assertIn("99   80元", (self.output / "canonical.md").read_text(encoding="utf-8"))
        self.assertEqual(len(self.run_conversion(paragraph(INTRO) + source, text)), 1)
        with self.assertRaisesRegex(processor.ProcessingError, "coverage"):
            self.run_conversion(paragraph(INTRO) + source, INTRO, INTRO)

    def test_same_title_at_distinct_levels_or_in_prose_is_ambiguous(self):
        title = '<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>Rates</w:t></w:r></w:p>'
        for duplicate in (paragraph("Rates"), title.replace("Heading1", "Heading2")):
            self.run_conversion(title + duplicate, "Rates\nRates")
            pages = json.loads((self.output / "manifest.json").read_bytes())["pages"]
            self.assertEqual(pages[0]["pageText"]["text"], "Rates\nRates")

    def test_table_crosses_pages_at_row_boundaries_only(self):
        rows = [[paragraph(v) for v in row] for row in [["City", "Rate"], ["Beijing", "80"], ["Shanghai", "90"]]]
        self.run_conversion(table(rows), "Before\nCity Rate\nBeijing 80\fShanghai 90\nAfter")
        pages = json.loads((self.output / "manifest.json").read_bytes())["pages"]
        self.assertEqual(pages[0]["pageText"]["text"], "Before\n| City | Rate |\n| --- | --- |\n| Beijing | 80 |")
        self.assertEqual(pages[1]["pageText"]["text"], "| Shanghai | 90 |\nAfter")
        canonical = (self.output / "canonical.md").read_bytes()
        for page in pages:
            self.assertEqual(canonical[page["canonicalStartByte"]:page["canonicalEndByte"]].decode(),
                             page["pageText"]["text"])
        for split in ["City Rate\nBeijing\f80\nShanghai 90", "City Rate\nBei\fjing 80\nShanghai 90",
                      "City Rate\nBeijing 80\fShanghai 77"]:
            self.run_conversion(table(rows), split)
            pages = json.loads((self.output / "manifest.json").read_bytes())["pages"]
            self.assertEqual([p["pageText"]["text"] for p in pages], split.split("\f"))

    def test_only_matching_native_text_gets_structure(self):
        heading = '<w:p><w:pPr><w:pStyle w:val="Heading2"/></w:pPr><w:r><w:t>Rates</w:t></w:r></w:p>'
        rows = [[paragraph(v) for v in row] for row in [["City", "Rate"], ["Beijing", "80"]]]
        self.run_conversion(heading + table(rows, True), "Rates\nCity Rate\nBeijing 80")
        page = json.loads((self.output / "manifest.json").read_bytes())["pages"][0]
        self.assertEqual(page["pageText"]["text"], "## Rates\n| City | Rate |\n| --- | --- |\n| Beijing | 80 |")
        self.assertEqual(page["pageText"]["spans"][0]["text"], page["pageText"]["text"])
        body = (self.output / "canonical.md").read_bytes()[page["canonicalStartByte"]:page["canonicalEndByte"]]
        self.assertEqual(processor.sha256_bytes(body), page["pageText"]["textSha256"])
        self.run_conversion(heading + table(rows), "Unrelated\nCity Rate\nBeijing 20")
        self.assertIn("Beijing 20", (self.output / "canonical.md").read_text(encoding="utf-8"))
