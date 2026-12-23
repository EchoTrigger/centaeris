"""Build the sidebar from the exact canonical bytes used for the citation."""

from .citation_sentences import MAX_SENTENCE_BYTES
from .material_contract import sha256_bytes
from .material_storage import read_verified_blocks


_CONTEXT_LINES = 12
_CONTEXT_BYTES = 8192


def _utf16_length(text):
    return len(text.encode("utf-16-le")) // 2


def _window(content, start, end):
    """Keep at most 12 lines on each side, clipping even a single oversized line."""
    left, right = max(0, start - _CONTEXT_BYTES), min(len(content), end + _CONTEXT_BYTES)
    while left < start and content[left] & 0xc0 == 0x80:
        left += 1
    while end < right < len(content) and content[right] & 0xc0 == 0x80:
        right -= 1
    before = content[left:start].split(b"\n")
    after = content[end:right].split(b"\n")
    if left and not content.startswith(b"\n", left - 1):
        before[0] = "…".encode() + before[0]
    if right < len(content) and not content.startswith(b"\n", right):
        after[-1] += "…".encode()
    return before[-(_CONTEXT_LINES + 1):], after[:_CONTEXT_LINES + 1]


def read_passage_lines(citation, representation):
    size = representation.canonicalTextSizeBytes
    locator = citation.locator
    start, end = locator.get("startByte"), locator.get("endByte")
    first, last = locator.get("startLine"), locator.get("endLine")
    if (any(type(n) is not int for n in (start, end, first, last))
            or not 0 <= start < end <= size
            or end - start > MAX_SENTENCE_BYTES or not 1 <= first <= last):
        raise ValueError("invalid passage bounds")
    # The extra byte distinguishes clipping inside a line from a newline on
    # the block boundary. _window aligns the visible edges to UTF-8.
    content, offset, preceding = read_verified_blocks(
        representation, max(0, start - _CONTEXT_BYTES - 1), min(size, end + _CONTEXT_BYTES + 1),
    )
    start, end = start - offset, end - offset
    selected = content[start:end]
    if (sha256_bytes(selected) != citation.evidenceSha256
            or preceding + content.count(b"\n", 0, start) + 1 != first
            or selected.count(b"\n") != last - first
            or not selected.strip()):
        raise ValueError("invalid passage evidence")

    before, after = _window(content, start, end)
    prefix, suffix = before.pop().decode(), after.pop(0).decode()
    rows = []
    number = first - len(before)
    for index, line in enumerate(before + selected.split(b"\n") + after, number):
        text = line.decode()
        leading = prefix if index == first else ""
        trailing = suffix if index == last else ""
        start_offset = end_offset = None
        if first <= index <= last and text:
            start_offset = _utf16_length(leading)
            end_offset = start_offset + _utf16_length(text)
        rows.append({"number": index, "text": leading + text + trailing,
                     "highlightStart": start_offset, "highlightEnd": end_offset})
    return rows
