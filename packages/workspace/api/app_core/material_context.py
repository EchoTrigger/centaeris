"""Original heading and table-header spans that accompany an indexed body."""

from .material_contract import KnowledgeError, sha256_bytes
from .material_identity import canonical_json


def segment_id(representation_id, ordinal, text_hash, spans):
    fields = [representation_id, ordinal, text_hash]
    if spans:
        return "segment:ctx:" + sha256_bytes(canonical_json([*fields, spans]))
    return "segment:" + sha256_bytes(canonical_json(fields))


def require_context(segment):
    if sha256_bytes(segment.boundedText.encode()) != segment.textSha256:
        raise KnowledgeError("material_segment_digest_mismatch")
    spans = segment.contextSpans
    if spans or segment.segmentId.startswith("segment:ctx:"):
        if segment.segmentId != segment_id(segment.representation_id, segment.ordinal, segment.textSha256, spans):
            raise KnowledgeError("material_segment_digest_mismatch")


def indexed_text(segment):
    require_context(segment)
    return "\n".join([span["text"] for span in segment.contextSpans] + [segment.boundedText])
