"""Locate a line using verified LF prefixes without materializing the document."""

import codecs
from bisect import bisect_right

from .material_block_index import BLOCK_BYTES
from .material_contract import KnowledgeError, MAX_READ_BYTES
from .material_storage import read_verified_blocks


def _after_lf(data, count):
    position = 0
    for _ in range(count):
        position = data.find(b"\n", position) + 1
        if not position:
            raise KnowledgeError("knowledge_storage_integrity_mismatch")
    return position


def read_line_window(representation, offset, limit, *, start_byte=None, keepends):
    """Return text, absolute byte position, total lines and whether the byte cap cut the window."""
    size = representation.canonicalTextSizeBytes
    if size <= 0:
        raise KnowledgeError("knowledge_storage_integrity_mismatch")
    last = (size - 1) // BLOCK_BYTES
    index = getattr(representation, "canonicalIndex", None)
    if (index is None or index.canonicalSha256 != representation.canonicalTextSha256
            or index.canonicalSizeBytes != size or len(index.blockFirstLines) != last + 1
            or not 1 <= index.lineCount <= size):
        raise KnowledgeError("knowledge_storage_integrity_mismatch")
    total = index.lineCount
    if offset > total:
        raise KnowledgeError("knowledge_read_offset_exceeds_content", 400)
    if offset == total:
        return "", size, total, False

    def block(index):
        pos = index * BLOCK_BYTES
        if not 0 <= pos < size:
            raise KnowledgeError("knowledge_storage_integrity_mismatch")
        return read_verified_blocks(representation, pos, pos + 1)

    ordinal = (start_byte // BLOCK_BYTES if start_byte is not None
               else bisect_right(index.blockFirstLines, offset) - 1)
    data, base, preceding = block(ordinal)
    pos = start_byte - base if start_byte is not None else _after_lf(data, offset - preceding)
    if not 0 <= pos <= len(data) or preceding + data.count(b"\n", 0, pos) != offset:
        raise KnowledgeError("knowledge_storage_integrity_mismatch")

    # Complete-line callers need one extra UTF-8 scalar to detect an oversized line.
    cap = MAX_READ_BYTES if keepends else MAX_READ_BYTES + 4
    payload = data[pos:]
    if ordinal < last and len(payload) < cap and payload.count(b"\n") < limit:
        following, _, following_prefix = block(ordinal + 1)
        if following_prefix != preceding + data.count(b"\n"):
            raise KnowledgeError("knowledge_storage_integrity_mismatch")
        payload += following
    start = base + pos
    raw = payload[:cap]
    if raw.count(b"\n") >= limit:
        raw = raw[:_after_lf(raw, limit)]
        partial = False
    else:
        partial = start + len(raw) < size
    text, _ = codecs.utf_8_decode(raw, "strict", not partial)
    return text, start, total, partial
