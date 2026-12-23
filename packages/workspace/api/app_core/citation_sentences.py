"""Locate citable sentences in a verified, contiguous slice of canonical text."""

import re
from bisect import bisect_right
from io import StringIO
from operator import itemgetter


# Do not promote an entire undelimited read window to a precise citation.
MAX_SENTENCE_BYTES = 4096
_NUMBER = r"[零〇一二三四五六七八九十百千万两\d]+"
_HEADING = re.compile(rf"#{{1,6}}\s|第{_NUMBER}[编章节](?:\s|$)|第{_NUMBER}条$")
_ITEM = re.compile(rf"第{_NUMBER}条|[•●]|[-+*]\s|[（(]{_NUMBER}[)）]|{_NUMBER}[、)）]|\d+\.\s")
_END = re.compile(r"""(?:[。！？!?]|\.(?=$|[\s"'”’）)\]}]))[。！？!?"'”’）)\]}」』]*""")


def _blocks(content):
    """Preserve soft line breaks, separating explicit headings, lists and table rows."""
    pending = []
    for line in StringIO(content):
        text = line.strip()
        standalone = not text or _HEADING.match(text) or text.startswith("|") or "\t" in text
        if pending and (standalone or _ITEM.match(text)):
            yield "".join(pending)
            pending.clear()
        if standalone:
            yield line
        else:
            pending.append(line)
    if pending:
        yield "".join(pending)


def _parts(content):
    for block in _blocks(content):
        item = _ITEM.match(block.lstrip())
        # Skip the period in a numbered list marker such as "1. Submit".
        offset = len(block) - len(block.lstrip()) + item.end() if item else 0
        cursor = 0
        for match in _END.finditer(block, offset):
            yield block[cursor:match.end()]
            cursor = match.end()
        if cursor < len(block):
            yield block[cursor:]


def sentence_spans(content: str, locator: dict, page_ranges: list):
    """Yield exact quotes with absolute half-open byte ranges and inclusive lines.

    The caller supplies a verified textSpan and ordered, nonoverlapping body
    ranges from the same representation. Synthetic page headers are outside
    those body ranges. A text-only source can have no page map.
    """
    if locator.get("kind") != "textSpan" or not content:
        return
    byte = locator["startByte"]
    line = locator["startLine"]
    page = bisect_right(page_ranges, byte, key=itemgetter(1))
    for part in _parts(content):
        base, first_line = byte, line
        byte += len(part.encode())
        line += part.count("\n")
        quote = part.strip()
        if not quote or not any(char.isalnum() for char in quote):
            continue
        # Without a terminator we cannot tell a multi-line read window
        # from a single wrapped sentence. Keep it as file-level evidence.
        if "\n" in quote and not _END.search(quote):
            continue
        prefix = part[:len(part) - len(part.lstrip())]
        start = base + len(prefix.encode())
        end = start + len(quote.encode())
        if end - start > MAX_SENTENCE_BYTES or end > locator["endByte"]:
            continue
        first_line += prefix.count("\n")
        first_page = last_page = None
        if page_ranges:
            while page < len(page_ranges) and page_ranges[page][1] <= start:
                page += 1
            if page == len(page_ranges) or page_ranges[page][0] > start:
                continue
            first_page = page_ranges[page][2]
            while page + 1 < len(page_ranges) and page_ranges[page + 1][0] < end:
                page += 1
            if page_ranges[page][1] < end:
                continue
            last_page = page_ranges[page][2]
        yield quote, {
            "kind": "textSpan", "precision": "sentence",
            "startByte": start, "endByte": end, "startLine": first_line,
            "endLine": first_line + quote.count("\n"), "pageStart": first_page, "pageEnd": last_page,
        }
