"""Stream section boundaries while retaining canonical coordinates for repeated context."""

import re
import json
from dataclasses import dataclass
from itertools import groupby
from operator import itemgetter


_HEADING = re.compile(r"^ {0,3}(#{1,6})[ \t]+(\S.*)")
_POLICY = re.compile(r"^[ \t　]*第[零〇一二三四五六七八九十百千万两0-9０-９]+([编章节条])")
_FENCE = re.compile(r"^ {0,3}(\x60{3,}|~{3,})")
_CELL = re.compile(r"(?<!\\)\|")
_DIVIDER = re.compile(r"\s*:?-+:?\s*")


@dataclass(frozen=True, slots=True)
class _Line:
    text: str
    offset: int
    byte: int
    number: int
    page: int

    def span(self, kind, text):
        return {
            "kind": kind, "text": text, "pageStart": self.page, "pageEnd": self.page,
            "startByte": self.byte, "endByte": self.byte + len(text.encode()),
            "startLine": self.number, "endLine": self.number,
        }


def _lines(pages):
    for index, page in enumerate(pages):
        start = offset = 0
        line = page.canonical_start_line
        while start < len(page.text):
            end = page.text.find("\n", start)
            if end < 0:
                break
            part = page.text[start:end + 1]
            yield _Line(part, page.logical_start + offset, page.canonical_start + offset, line, page.number)
            start = end + 1
            line += 1
            offset += len(part.encode())
        last = page.text[start:] + ("\n" if index + 1 < len(pages) else "")
        if last:
            yield _Line(last, page.logical_start + offset, page.canonical_start + offset, line, page.number)


def _heading(text):
    if markdown := _HEADING.match(text):
        return len(markdown[1]), text
    if policy := _POLICY.match(text):
        rest = text[policy.end():]
        if rest and not rest[0].isspace() and (policy[1] == "条" or re.search(r"[。？！；，]", rest)):
            return None
        # An article line can contain the whole rule. Repeat only its number.
        return 7 + "编章节条".index(policy[1]), policy[0] if policy[1] == "条" else text
    return None


def _cells(text):
    if "|" not in text:
        return []
    cells = _CELL.split(text.strip())
    if len(cells) < 2:
        return []
    return cells[int(not cells[0]):len(cells) - int(not cells[-1])]


def _annotated_lines(pages):
    lines = iter(_lines(pages))
    headings = {}
    fence = None
    line = next(lines, None)
    while line:
        text = line.text.rstrip("\r\n")
        following = next(lines, None)
        if fence:
            if (close := _FENCE.match(text)) and close[1].startswith(fence) and not text[close.end():].strip():
                fence = None
        elif opened := _FENCE.match(text):
            fence = opened[1]
        elif heading := _heading(text):
            depth, title = heading
            headings = {level: span for level, span in headings.items() if level < depth}
            headings[depth] = line.span("heading", title)
        elif following and (cells := _cells(text)):
            divider = _cells(following.text)
            if len(divider) == len(cells) and all(_DIVIDER.fullmatch(d) for d in divider):
                context = (*headings.values(), line.span("tableHeader", text))
                yield context, line
                yield context, following
                line = next(lines, None)
                while line and len(_cells(line.text)) == len(cells):
                    yield context, line
                    line = next(lines, None)
                continue
        yield tuple(headings.values()), line
        line = following


def sections(pages):
    for context, rows in groupby(_annotated_lines(pages), key=itemgetter(0)):
        yield context, map(itemgetter(1), rows)


def prior_context(context, start_byte, remaining):
    """Carry nearest headings and the table header, never displacing body evidence."""
    result = []
    for span in reversed(context):
        size = len(json.dumps(span, ensure_ascii=False).encode()) + 2
        if span["endByte"] <= start_byte and size <= remaining:
            result.append(span)
            remaining -= size
    return result[::-1]
