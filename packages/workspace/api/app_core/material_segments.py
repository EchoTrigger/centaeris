"""Build searchable document spans from a validated canonical representation."""

import re
from bisect import bisect_right
from dataclasses import dataclass
from itertools import chain
from operator import attrgetter

from .material_contract import sha256_bytes
from .material_context import segment_id
from .material_identity import canonical_json
from .material_structure import prior_context, sections


MAX_SEGMENT_BYTES = 32 * 1024
_TARGET_UTF16 = 512
_OVERLAP_UTF16 = 80
_BODY_UTF16 = _TARGET_UTF16 - _OVERLAP_UTF16 - 2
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


def _sentence_parts(lines):
    # A match at line end may still consume punctuation and whitespace on
    # the next line. Only defer the boundary while that suffix continues.
    consuming_tail = False
    for row in lines:
        text = row.text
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


def _sentences(lines, offset):
    start = end = offset
    utf16 = 0
    for text, completes_sentence in _sentence_parts(lines):
        end += len(text.encode("utf-8"))
        utf16 += len(text.encode("utf-16-le")) // 2
        if completes_sentence:
            yield _Sentence(start, end, utf16)
            start, utf16 = end, 0
    if start < end:
        yield _Sentence(start, end, utf16)


def _prose_ranges(lines):
    first = next(lines)
    start = first.offset
    body = []
    width = 0
    for sentence in _sentences(chain((first,), lines), start):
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


def _table_ranges(lines, pages):
    header, divider = next(lines), next(lines)
    start = header.offset
    end = divider.offset + len(divider.text.encode())
    header_size = len((header.text + divider.text).encode("utf-16-le")) // 2
    width = header_size
    for row in lines:
        size = len(row.text.encode("utf-16-le")) // 2
        row_end = row.offset + len(row.text.encode())
        if not _fits(pages, start, row_end) or (width > header_size and width + size > _TARGET_UTF16):
            yield start, end
            start = row.offset
            width = header_size
        width += size
        end = row_end
    yield start, end


def _fits(pages, start, end):
    physical_start = pages[_page_index(pages, start)].canonical_offset(start)
    return end - start <= MAX_SEGMENT_BYTES and _physical_end(pages, end) - physical_start <= MAX_SEGMENT_BYTES


def _window_ranges(pages, canonical):
    # Attach a run of bare ancestor titles to the first child, so the titles
    # do not compete with the evidence for a place in the search results.
    pending = None
    for context, lines in sections(pages):
        table = context and context[-1]["kind"] == "tableHeader"
        for start, end in (_table_ranges(lines, pages) if table else _prose_ranges(lines)):
            bare = (context and not table
                    and context[-1]["startByte"] == pages[_page_index(pages, start)].canonical_offset(start)
                    and not canonical[context[-1]["endByte"]:_physical_end(pages, end)].strip())
            if pending:
                parent_start, _, parent = pending
                if len(context) > len(parent) and context[:len(parent)] == parent and _fits(pages, parent_start, end):
                    start = parent_start
                else:
                    yield pending
                pending = None
            if bare:
                pending = start, end, context
            else:
                yield start, end, context
    if pending:
        yield pending


def _page_index(pages: list[_BodyPage], offset: int) -> int:
    return bisect_right(pages, offset, key=attrgetter("logical_start")) - 1


def _physical_end(pages: list[_BodyPage], end: int) -> int:
    return pages[_page_index(pages, end - 1)].canonical_offset(end)


def _wire_size(raw: bytes) -> int:
    # A JSON string may expand sixfold. Exclude its two enclosing quotes.
    # The cap search probes byte offsets, including partial UTF-8 characters.
    return len(canonical_json(raw.decode("utf-8", errors="ignore"))) - 2


def _capped_end(pages: list[_BodyPage], canonical: bytes, start: int, end: int) -> int:
    page = pages[_page_index(pages, start)]
    physical_start = page.canonical_offset(start)
    physical_limit = physical_start + MAX_SEGMENT_BYTES
    limit = min(end, start + MAX_SEGMENT_BYTES)
    if _physical_end(pages, limit) > physical_limit:
        limit = start + bisect_right(
            range(start + 1, limit + 1), physical_limit, key=lambda offset: _physical_end(pages, offset)
        )
    def encoded_length(offset):
        return _wire_size(canonical[physical_start:_physical_end(pages, offset)])

    if encoded_length(limit) > MAX_SEGMENT_BYTES:
        limit = start + bisect_right(range(start + 1, limit + 1), MAX_SEGMENT_BYTES, key=encoded_length)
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
    for start, end, context in _window_ranges(pages, canonical):
        physical_start = pages[_page_index(pages, start)].canonical_offset(start)
        if (_fits(pages, start, end)
                and _wire_size(canonical[physical_start:_physical_end(pages, end)]) <= MAX_SEGMENT_BYTES):
            yield start, end, context
        else:
            # The previous window already covered the overlap. Split only
            # the fresh text to avoid reindexing an unbounded sentence.
            start = previous_end
            while start < end:
                part_end = _capped_end(pages, canonical, start, end)
                yield start, part_end, context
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
    for start, end, context in _bounded_ranges(pages, canonical):
        first_index = _page_index(pages, start)
        last_index = _page_index(pages, end - 1)
        first, last = pages[first_index], pages[last_index]
        start_byte, end_byte = first.canonical_offset(start), last.canonical_offset(end)
        physical = canonical[start_byte:end_byte]
        logical = physical
        if first is not last or len(physical) != end - start:
            logical = _logical_bytes(pages[first_index:last_index + 1], canonical, start, end)
        if not logical.strip():
            continue
        ordinal = len(segments)
        text_hash = sha256_bytes(logical)
        spans = prior_context(context, start_byte, MAX_SEGMENT_BYTES - max(_wire_size(physical), len(logical)))

        if first is not line_page:
            line_offset, line = first.canonical_start, first.canonical_start_line
        if start_byte >= line_offset:
            line += canonical.count(b"\n", line_offset, start_byte)
        else:
            line -= canonical.count(b"\n", start_byte, line_offset)
        line_page, line_offset = first, start_byte

        segments.append({
            "segmentId": segment_id(representation_id, ordinal, text_hash, spans),
            "ordinal": ordinal,
            "boundedText": logical.decode("utf-8"),
            "textSha256": text_hash,
            "canonicalSpanText": None if logical == physical else physical.decode("utf-8"),
            "contextSpans": spans,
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
