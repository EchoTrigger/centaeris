"""Build searchable document spans from a validated canonical representation."""

import re
from bisect import bisect_right
from dataclasses import dataclass
from operator import attrgetter

from .material_contract import sha256_bytes
from .material_identity import canonical_json


MAX_SEGMENT_BYTES = 32 * 1024
_BODY_UTF16 = 430
_OVERLAP_UTF16 = 80
_SENTENCE_TAIL_PATTERN = r"""[\s。！？!?"'”’）)\]}]*"""
_SENTENCE_TAIL = re.compile(_SENTENCE_TAIL_PATTERN)
_SENTENCE_BOUNDARY = re.compile(r"""(?:[。！？!?]|\.(?=$|[\s"'”’）)\]}]))""" + _SENTENCE_TAIL_PATTERN)


@dataclass(frozen=True, slots=True)
class _BodyPage:
    number: int
    text: str
    logical_start: int
    canonical_start: int
    canonical_end: int
    canonical_start_line: int
    canonical_separator: int

    @property
    def logical_end(self) -> int:
        return self.logical_start + self.canonical_end - self.canonical_start

    def canonical_offset(self, logical_offset: int) -> int:
        return min(self.canonical_end + self.canonical_separator,
                   self.canonical_start + logical_offset - self.logical_start)


def _body_pages(manifest: dict, canonical: bytes) -> list[_BodyPage]:
    entries = [entry for entry in manifest["pages"] if entry["pageText"]["text"]]
    pages = []
    logical_start = 0
    for index, entry in enumerate(entries):
        end = entry["canonicalEndByte"]
        has_separator = (
            index + 1 < len(entries)
            and end < entries[index + 1]["canonicalStartByte"]
            and canonical[end:end + 1] == b"\n"
        )
        page = _BodyPage(entry["pageText"]["page"], entry["pageText"]["text"], logical_start,
                         entry["canonicalStartByte"], end, entry["canonicalStartLine"], int(has_separator))
        pages.append(page)
        logical_start = page.logical_end + 1
    return pages


def _sentence_parts(pages: list[_BodyPage]):
    # A match at page end may still consume punctuation and whitespace on
    # the next page. Only defer the boundary while that suffix continues.
    consuming_tail = False
    for index, page in enumerate(pages):
        if index:
            yield "\n", False
        text = page.text
        start = 0
        if consuming_tail:
            start = _SENTENCE_TAIL.match(text).end()
            if start == len(text):
                yield text, False
                continue
            yield text[:start], True
            consuming_tail = False
        for match in _SENTENCE_BOUNDARY.finditer(text, start):
            end = match.end()
            consuming_tail = end == len(text)
            yield text[start:end], not consuming_tail
            start = end
        if start < len(text):
            yield text[start:], False


@dataclass(frozen=True, slots=True)
class _Sentence:
    start: int
    end: int
    utf16: int


def _sentences(pages: list[_BodyPage]):
    start = end = utf16 = 0
    for text, completes_sentence in _sentence_parts(pages):
        end += len(text.encode("utf-8"))
        utf16 += len(text.encode("utf-16-le")) // 2
        if completes_sentence:
            yield _Sentence(start, end, utf16)
            start, utf16 = end, 0
    if start < end:
        yield _Sentence(start, end, utf16)


def _window_ranges(pages: list[_BodyPage]):
    start = width = 0
    body = []
    for sentence in _sentences(pages):
        if body and width + sentence.utf16 > _BODY_UTF16:
            yield start, body[-1].end
            last = body.pop()
            start, overlap = last.start, last.utf16
            for earlier in reversed(body):
                if overlap + earlier.utf16 > _OVERLAP_UTF16:
                    break
                start = earlier.start
                overlap += earlier.utf16
            body.clear()
            width = 0
        body.append(sentence)
        width += sentence.utf16
    if body:
        yield start, body[-1].end


def _page_index(pages: list[_BodyPage], offset: int) -> int:
    return bisect_right(pages, offset, key=attrgetter("logical_start")) - 1


def _physical_end(pages: list[_BodyPage], end: int) -> int:
    return pages[_page_index(pages, end - 1)].canonical_offset(end)


def _capped_end(pages: list[_BodyPage], canonical: bytes, start: int, end: int) -> int:
    page = pages[_page_index(pages, start)]
    physical_limit = page.canonical_offset(start) + MAX_SEGMENT_BYTES
    limit = min(end, start + MAX_SEGMENT_BYTES)
    if _physical_end(pages, limit) > physical_limit:
        limit = start + bisect_right(
            range(start + 1, limit + 1), physical_limit, key=lambda offset: _physical_end(pages, offset)
        )
    if limit < end:
        page = pages[_page_index(pages, limit)]
        # A logical separator belongs to the preceding body even if a
        # large canonical gap makes it impossible to cross in this piece.
        if limit == page.logical_end:
            limit -= 1
        while canonical[page.canonical_offset(limit)] & 0b1100_0000 == 0b1000_0000:
            limit -= 1
    return limit


def _bounded_ranges(pages: list[_BodyPage], canonical: bytes):
    previous_end = 0
    for start, end in _window_ranges(pages):
        physical_start = pages[_page_index(pages, start)].canonical_offset(start)
        if end - start <= MAX_SEGMENT_BYTES and _physical_end(pages, end) - physical_start <= MAX_SEGMENT_BYTES:
            yield start, end
        else:
            # The previous window already covered the overlap. Split only
            # the fresh text to avoid reindexing an unbounded sentence.
            start = previous_end
            while start < end:
                part_end = _capped_end(pages, canonical, start, end)
                yield start, part_end
                start = part_end
        previous_end = end


def _logical_bytes(pages: list[_BodyPage], canonical: bytes, start: int, end: int) -> bytes:
    parts = []
    for page in pages:
        left = page.canonical_offset(max(start, page.logical_start))
        right = page.canonical_offset(min(end, page.logical_end))
        parts.append(canonical[left:right])
        if end > page.logical_end:
            parts.append(b"\n")
    return b"".join(parts)


def build_search_segments(representation_id: str, manifest: dict, canonical: bytes) -> list[dict]:
    """Index page text joined by LF and locate each window in the stored Markdown."""
    pages = _body_pages(manifest, canonical)
    segments = []
    line_page = None
    line_offset = line = 0
    for ordinal, (start, end) in enumerate(_bounded_ranges(pages, canonical)):
        first_index = _page_index(pages, start)
        last_index = _page_index(pages, end - 1)
        first, last = pages[first_index], pages[last_index]
        start_byte, end_byte = first.canonical_offset(start), last.canonical_offset(end)
        physical = canonical[start_byte:end_byte]
        logical = physical
        if first is not last or len(physical) != end - start:
            logical = _logical_bytes(pages[first_index:last_index + 1], canonical, start, end)
        text_hash = sha256_bytes(logical)
        identity = sha256_bytes(canonical_json([representation_id, ordinal, text_hash]))

        if first is not line_page:
            line_offset, line = first.canonical_start, first.canonical_start_line
        if start_byte >= line_offset:
            line += canonical.count(b"\n", line_offset, start_byte)
        else:
            line -= canonical.count(b"\n", start_byte, line_offset)
        line_page, line_offset = first, start_byte

        segments.append({
            "segmentId": f"segment:{identity}",
            "ordinal": ordinal,
            "boundedText": logical.decode("utf-8"),
            "textSha256": text_hash,
            "canonicalSpanText": None if logical == physical else physical.decode("utf-8"),
            "locator": {
                "kind": "textSpan",
                "pageStart": first.number,
                "pageEnd": last.number,
                "startByte": start_byte,
                "endByte": end_byte,
                "startLine": line,
                "endLine": line + physical.count(b"\n"),
            },
        })
    return segments
