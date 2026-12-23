from unittest import TestCase

from .citation_sentences import MAX_SENTENCE_BYTES, sentence_spans


def locate(text, *, start=0, line=1, pages=()):
    locator = {
        "kind": "textSpan", "startByte": start, "endByte": start + len(text.encode()),
        "startLine": line, "endLine": line + text.count("\n"),
    }
    return list(sentence_spans(text, locator, list(pages)))


class CitationSentenceTests(TestCase):
    def test_two_rules_share_a_line_without_sharing_a_character(self):
        first = "第二十六条 研究生确属特殊\n原因，符合条件的，可\n申请转专业。"
        second = "转专业原则上只能在相近专业间进行，\n学术学位和专业学位之间不得转换。"
        text = "　" + first + second + "\n"
        start = 517
        (a, left), (b, right) = locate(text, start=start, line=190, pages=[(500, 970, 8)])
        self.assertEqual((a, b), (first, second))
        self.assertEqual((left["startLine"], left["endLine"]), (190, 192))
        self.assertEqual((right["startLine"], right["endLine"]), (192, 193))
        self.assertEqual(left["endByte"], right["startByte"])
        for quote, span in ((a, left), (b, right)):
            self.assertEqual(text.encode()[span["startByte"] - start:span["endByte"] - start].decode(), quote)
            self.assertEqual((span["pageStart"], span["pageEnd"]), (8, 8))
            self.assertEqual((span["kind"], span["precision"]), ("textSpan", "sentence"))

    def test_repetition_and_astral_characters_keep_distinct_offsets(self):
        quote = "𠮷🙂，允许吗？！”"
        text = "\n  " + quote + "\r\n  " + quote
        spans = locate(text)
        self.assertEqual([q for q, _ in spans], [quote, quote])
        self.assertEqual([s["startByte"] for _, s in spans], [3, len(text.encode()) - len(quote.encode())])
        self.assertEqual([s["startLine"] for _, s in spans], [2, 3])
        self.assertTrue(all(s["pageStart"] is None and s["pageEnd"] is None for _, s in spans))

    def test_only_canonical_page_bodies_are_citable(self):
        heading = "# Rules.docx\n\n## Page 1\n\n"
        first, last = "第一条 规则。", "第二条 规定。"
        before = heading + first + "\n\n## Page 2\n\n\n\n## Page 3\n\n"
        text = before + last + "\n\n"
        empty = len((heading + first + "\n\n## Page 2\n\n").encode())
        pages = [(len(heading.encode()), len((heading + first).encode()), 1),
                 (empty, empty, 2),
                 (len(before.encode()), len((before + last).encode()), 3)]
        spans = locate(text, pages=pages)
        self.assertEqual([(q, s["pageStart"], s["pageEnd"]) for q, s in spans],
                         [(first, 1, 1), (last, 3, 3)])
        self.assertEqual(spans[-1][1]["startLine"], before.count("\n") + 1)

    def test_soft_wrap_crosses_page_and_a_boundary_excludes_the_next_page(self):
        cross = locate("A. B\nC.", pages=[(0, 2, 1), (2, 5, 2), (5, 7, 3)])
        self.assertEqual([(q, s["pageStart"], s["pageEnd"]) for q, s in cross],
                         [("A.", 1, 1), ("B\nC.", 2, 3)])

    def test_policy_headings_lists_decimals_and_table_rows(self):
        text = ("第六章 转学\n第二十六条 须经学校\n批准。\n（一）材料齐备\n（二）通过审核\n"
                "# Fees\n1. Pay 3.14 USD. Keep proof!\n2. No refunds\n\n"
                "| Item | Cost |\n|---|---|\n| Fee | 3.14 |\n\n下一段")
        self.assertEqual([q for q, _ in locate(text)], [
            "第六章 转学", "第二十六条 须经学校\n批准。", "（一）材料齐备", "（二）通过审核",
            "# Fees", "1. Pay 3.14 USD.", "Keep proof!", "2. No refunds",
            "| Item | Cost |", "| Fee | 3.14 |", "下一段",
        ])

    def test_never_truncate_an_oversize_sentence_into_a_false_match(self):
        long = "甲" * (MAX_SENTENCE_BYTES // 3 + 1) + "。"
        [(quote, span)] = locate(long + "可定位。")
        self.assertEqual(quote, "可定位。")
        self.assertEqual(span["startByte"], len(long.encode()))
        self.assertEqual(locate(" \t\n\n"), [])
        self.assertEqual(list(sentence_spans("not text", {"kind": "pageRegion"}, [])), [])

    def test_unpunctuated_window_does_not_claim_sentence_precision(self):
        window = "普通内容\n" * 200
        self.assertEqual(locate(window), [])
        [(quote, span)] = locate(window + "\n可定位。")
        self.assertEqual(quote, "可定位。")
        self.assertEqual(span["startLine"], 202)
        self.assertEqual(span["startByte"], len((window + "\n").encode()))
