import hashlib
import json
from unittest import TestCase

from .material_segments import build_search_segments


REPRESENTATION_ID = "representation:sha256:" + "a" * 64
PAGE_GAP = "\n\n## Page {number}\n\n"
BYTE_LIMIT = 32 * 1024


def source_pages(*texts, gap=PAGE_GAP):
    canonical = bytearray(b"# Source filename\n\n")
    pages = []
    for number, text in enumerate(texts, 1):
        canonical.extend(gap.format(number=number).encode())
        start = len(canonical)
        start_line = canonical.count(b"\n") + 1
        canonical.extend(text.encode())
        pages.append({
            "pageText": {"page": number, "text": text},
            "canonicalStartByte": start,
            "canonicalEndByte": len(canonical),
            "canonicalStartLine": start_line,
            "canonicalEndLine": start_line + text.count("\n"),
        })
    canonical.extend(b"\n\n")
    return {"pages": pages}, bytes(canonical)


class MaterialSearchSegmentTests(TestCase):
    def segments(self, manifest, canonical):
        segments = build_search_segments(REPRESENTATION_ID, manifest, canonical)
        for ordinal, segment in enumerate(segments):
            locator = segment["locator"]
            start, end = locator["startByte"], locator["endByte"]
            physical = canonical[start:end].decode()
            logical = segment["boundedText"]
            self.assertGreater(end, start)
            self.assertLessEqual(end - start, BYTE_LIMIT)
            self.assertLessEqual(len(logical.encode()), BYTE_LIMIT)
            self.assertEqual(locator["startLine"], canonical.count(b"\n", 0, start) + 1)
            self.assertEqual(locator["endLine"], canonical.count(b"\n", 0, end) + 1)
            self.assertEqual(segment["canonicalSpanText"], None if physical == logical else physical)
            self.assertEqual(segment["ordinal"], ordinal)
            text_hash = "sha256:" + hashlib.sha256(logical.encode()).hexdigest()
            self.assertEqual(segment["textSha256"], text_hash)
            fields = [REPRESENTATION_ID, ordinal, text_hash]
            if segment["contextSpans"]:
                fields.append(segment["contextSpans"])
            identity = json.dumps(fields, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
            prefix = "segment:ctx:" if segment["contextSpans"] else "segment:"
            self.assertEqual(segment["segmentId"], prefix + "sha256:" + hashlib.sha256(identity).hexdigest())
        return segments

    def test_cross_page_segment_indexes_body_and_returns_exact_canonical_span(self):
        first, last = "版本1.2：𠮷！？”", "再一行。\n结束"
        manifest, canonical = source_pages(first, "", last)
        [segment] = self.segments(manifest, canonical)
        self.assertEqual(segment["boundedText"], first + "\n" + last)
        self.assertEqual(segment["locator"]["pageStart"], 1)
        self.assertEqual(segment["locator"]["pageEnd"], 3)
        self.assertEqual(segment["locator"]["startByte"], manifest["pages"][0]["canonicalStartByte"])
        self.assertEqual(segment["locator"]["endByte"], manifest["pages"][2]["canonicalEndByte"])
        self.assertIn("## Page 2", segment["canonicalSpanText"])
        self.assertIn("## Page 3", segment["canonicalSpanText"])

    def test_trailing_punctuation_and_whitespace_advance_across_pages(self):
        first = "甲" * 419 + "."
        suffix = "？”\t\u2003"
        last = "乙" * 425 + "。"
        manifest, canonical = source_pages(first, suffix, last)
        segments = self.segments(manifest, canonical)
        self.assertEqual([segment["boundedText"] for segment in segments],
                         [first + "\n" + suffix + "\n", first + "\n" + suffix + "\n" + last])
        self.assertEqual([segment["locator"]["pageEnd"] for segment in segments], [2, 3])
        self.assertEqual(segments[0]["locator"]["endByte"], manifest["pages"][1]["canonicalEndByte"] + 1)

    def test_utf16_budget_and_complete_sentence_overlap(self):
        a, b, c = (ch + "𠮷" * 105 + "。" for ch in "甲乙丙")
        manifest, canonical = source_pages(a + b + c)
        segments = self.segments(manifest, canonical)
        self.assertEqual([segment["boundedText"] for segment in segments], [a + b, b + c])
        self.assertTrue(all(segment["canonicalSpanText"] is None for segment in segments))

    def test_decimal_period_and_greek_question_mark_do_not_end_the_sentence(self):
        first = "α" * 428 + "1.2;" + "β" * 20 + "?"
        second = "γ" * 200 + "!"
        manifest, canonical = source_pages(first + second)
        segments = self.segments(manifest, canonical)
        self.assertEqual([segment["boundedText"] for segment in segments], [first, first + second])

    def test_up_to_eighty_utf16_units_of_overlap_stay_in_previous_body(self):
        sentence = "甲" * 14 + "。"
        manifest, canonical = source_pages(sentence * 32)
        segments = self.segments(manifest, canonical)
        self.assertEqual([segment["boundedText"] for segment in segments], [sentence * 28, sentence * 9])

    def test_an_empty_document_has_no_search_segments(self):
        manifest, canonical = source_pages("", "")
        self.assertEqual(self.segments(manifest, canonical), [])

    def test_oversized_sentence_splits_at_utf8_boundaries_without_reindexing_overlap(self):
        long_sentence = "甲" * 9_001 + "𠮷" * 2_001 + "。"
        manifest, canonical = source_pages(long_sentence + "乙。")
        segments = self.segments(manifest, canonical)
        self.assertEqual(len(segments), 3)
        self.assertEqual("".join(segment["boundedText"] for segment in segments), long_sentence + "乙。")
        self.assertEqual(len(segments[0]["boundedText"].encode()), 32_767)

    def test_large_canonical_gap_preserves_body_and_attaches_separator_to_prior_page(self):
        first = "a" * BYTE_LIMIT
        manifest, canonical = source_pages(first, "末。", gap="\n" + "界" * 11_000 + "\n")
        segments = self.segments(manifest, canonical)
        self.assertEqual([segment["boundedText"] for segment in segments], [first[:-1], "a\n", "末。"])
        self.assertEqual([segment["locator"]["pageStart"] for segment in segments], [1, 1, 2])
        self.assertEqual([segment["locator"]["pageEnd"] for segment in segments], [1, 1, 2])

    def test_separator_without_a_real_gap_has_exact_canonical_evidence(self):
        manifest, canonical = source_pages("甲。", "乙。", gap="")
        [segment] = self.segments(manifest, canonical)
        self.assertEqual(segment["boundedText"], "甲。\n乙。")
        self.assertEqual(segment["canonicalSpanText"], "甲。乙。")

    def test_markdown_heading_path_resets_overlap_and_tracks_original_locations(self):
        sentence = "正文" * 69 + "。"
        manifest, canonical = source_pages("# 学校\n## 住宿\n" + sentence * 4, "## 交通\n" + sentence * 4)
        segments = self.segments(manifest, canonical)
        travel = [row for row in segments if "## 交通" in row["boundedText"]]
        self.assertEqual(len(travel), 1)
        self.assertTrue(travel[0]["boundedText"].startswith("## 交通"))
        for segment in segments:
            for context in segment["contextSpans"]:
                start, end = context["startByte"], context["endByte"]
                self.assertLessEqual(end, segment["locator"]["startByte"])
                self.assertEqual(context["text"], canonical[start:end].decode())
                self.assertEqual(context["startLine"], canonical.count(b"\n", 0, start) + 1)
                self.assertEqual(context["endLine"], canonical.count(b"\n", 0, end) + 1)
        self.assertEqual([c["text"] for c in segments[-1]["contextSpans"]], ["# 学校", "## 交通"])
        self.assertEqual([c["pageStart"] for c in segments[-1]["contextSpans"]], [1, 2])

    def test_policy_article_does_not_overlap_the_previous_rule(self):
        text = "第一章 总则\n第一节 范围\n第一条 甲方享有权利。\n第二条 乙方承担义务。"
        segments = self.segments(*source_pages(text))
        self.assertEqual(segments[-1]["boundedText"], "第二条 乙方承担义务。")
        self.assertEqual([c["text"] for c in segments[-1]["contextSpans"]], ["第一章 总则", "第一节 范围"])

    def test_table_preserves_rows_including_punctuation_and_reuses_exact_header(self):
        header = "| 城市 | 费用标准 |"
        rows = [f"| {n} | 费用。{'𠮷' * 139} |" for n in range(4)]
        table = "\n".join([header, "| :--- | ---: |", *rows])
        segments = self.segments(*source_pages("# 差旅费\n" + table + "\n表后正文。"))
        hits = [row for row in segments if "费用。" in row["boundedText"]]
        self.assertEqual(len(hits), 4)
        self.assertIn(header, hits[0]["boundedText"])
        for hit, row in zip(hits, rows):
            self.assertIn(row, hit["boundedText"])
            self.assertNotIn("表后正文", hit["boundedText"])
        for hit in hits[1:]:
            self.assertEqual([c["text"] for c in hit["contextSpans"]], ["# 差旅费", header])
            self.assertEqual(hit["contextSpans"][-1]["kind"], "tableHeader")
            self.assertNotIn(header, hit["boundedText"])
        self.assertEqual([c["text"] for c in segments[-1]["contextSpans"]], ["# 差旅费"])

    def test_markdown_fence_excludes_synthetic_headings_and_tables(self):
        text = "# 外层\n```md\n# 示例\n|名字|\n|---|\n|测试|\n```\n正文。"
        [segment] = self.segments(*source_pages(text))
        self.assertEqual(segment["boundedText"], text)
        self.assertEqual(segment["contextSpans"], [])

    def test_oversize_context_never_displaces_body(self):
        segments = self.segments(*source_pages("# " + "章" * 12_000 + "\n## 子项\n正文。"))
        self.assertTrue(segments[-1]["boundedText"].endswith("正文。"))
        for segment in segments:
            size = sum(len(c["text"].encode()) for c in segment["contextSpans"])
            self.assertLessEqual(size + len(segment["boundedText"].encode()), BYTE_LIMIT)

    def test_json_escaping_cannot_block_a_whole_search_page(self):
        for char in ('\\', '"', '\t', '\x01'):
            text = "ledger " + (char * 10 + "𠮷") * 2200 + " end"
            parts = self.segments(*source_pages(text))
            self.assertEqual("".join(p["boundedText"] for p in parts), text)
            for part in parts:
                self.assertLessEqual(len(json.dumps(part["boundedText"], ensure_ascii=False).encode()) - 2,
                                     BYTE_LIMIT)

    def test_pipe_table_keeps_a_row_intact_when_only_header_overflows_the_hard_cap(self):
        row = "|" + "x" * (BYTE_LIMIT - 2) + "|"
        table = "| Rate |\n| --- |\n" + row
        [header, data] = self.segments(*source_pages(table))
        self.assertIn("Rate", header["boundedText"])
        self.assertEqual(data["boundedText"], row)
        self.assertEqual(data["contextSpans"], [])

    def test_chapter_and_escaped_table_header_on_previous_page(self):
        title, header = "第一章总则", r"| 费用\|标准 | 金额 |"
        row = "| 住宿 | " + "乙" * 310 + " |"
        manifest, canonical = source_pages(title + "\n" + header + "\n| --- | --- |\n" + row, row)
        segments = self.segments(manifest, canonical)
        last = segments[-1]
        self.assertEqual(last["locator"]["pageStart"], 2)
        self.assertEqual(last["boundedText"], row)
        self.assertEqual([c["text"] for c in last["contextSpans"]], [title, header])
        for context in last["contextSpans"]:
            self.assertEqual(context["pageStart"], 1)
            self.assertEqual(canonical[context["startByte"]:context["endByte"]].decode(), context["text"])

    def test_nested_titles_do_not_compete_with_their_body_or_table(self):
        prose = "# 学校\n\n## 住宿\n正文。"
        table = "第一章 总则\n第一节 费用\n| 类型 | 金额 |\n| --- | --- |\n| 住宿 | 200 |"
        for text in [prose, table]:
            with self.subTest(text=text):
                [segment] = self.segments(*source_pages(text))
                self.assertEqual(segment["boundedText"], text)
                self.assertEqual(segment["contextSpans"], [])
