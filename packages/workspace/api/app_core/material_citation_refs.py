"""Bind verified material text to stable, run-local sentence references."""

from itertools import chain

from django.db.models import F, Func, JSONField, Value

from .citation_sentences import sentence_spans
from .material_contract import sha256_bytes
from .models import DerivedRepresentation


def page_maps(items):
    # Fetch only the boundary vectors, never the page text, OCR boxes or images.
    ids = {item["representationId"] for item in items if item.get("citationAllowed")}

    def column(path):
        return Func(F("manifest"), Value("$.pages[*]." + path),
                    function="jsonb_path_query_array", output_field=JSONField())

    rows = DerivedRepresentation.objects.filter(pk__in=ids).values_list(
        "pk", column("canonicalStartByte"), column("canonicalEndByte"), column("pageText.page"))
    return {pk: list(zip(starts, ends, pages, strict=True)) for pk, starts, ends, pages in rows}


def number_passages(item, row, pages, sequence, ordinal, budget):
    """Annotate only the model copy. The canonical slice and its hash stay unchanged."""
    locator = item["locator"]
    if locator.get("kind") != "textSpan" or "startByte" not in locator:
        return item, ordinal, 0
    ranges = pages.get(item["representationId"], [])
    if locator.get("pageStart") is not None and not ranges:
        return item, ordinal, 0
    raw = item["content"].encode()
    if len(raw) != locator["endByte"] - locator["startByte"] or sha256_bytes(raw) != item["evidenceSha256"]:
        raise ValueError("material_sentence_source_mismatch")
    spans = sentence_spans(item["content"], locator, ranges)
    first = next(spans, None)
    if first is None:
        return item, ordinal, 0
    if first[0] == item["content"].strip():
        row["sentenceRefs"] = {row["citationRef"]: _selection(*first)}
        return item, ordinal, 0
    # Existing tool-item references end in 01..20. The reserved 00 suffix
    # and fixed-width ordinal keep sentence IDs distinct across calls.
    selections = {}
    chunks = []
    cursor = 0
    extra = len("numbered")
    original = ordinal
    for quote, span in chain([first], spans):
        ref = f"S{sequence}{ordinal + 1:03d}00"
        marker = f"[{ref}]".encode()
        if ordinal >= 999 or extra + len(marker) > budget:
            return item, original, 0
        extra += len(marker)
        ordinal += 1
        offset = span["startByte"] - locator["startByte"]
        gap = raw[cursor:offset]
        if gap.strip():
            chunks.append(b"[context]")
            extra += len(b"[context]")
        chunks.extend((gap, marker, quote.encode()))
        cursor = span["endByte"] - locator["startByte"]
        selections[ref] = _selection(quote, span)
    if raw[cursor:].strip():
        chunks.append(b"[context]")
        extra += len(b"[context]")
    if extra > budget:
        return item, original, 0
    chunks.append(raw[cursor:])
    row["sentenceRefs"] = selections
    numbered = dict(item)
    del numbered["content"]
    del numbered["citationRef"]
    del row["citationRef"]
    numbered["numberedContent"] = b"".join(chunks).decode()
    return numbered, ordinal, extra


def _selection(quote, span):
    return {"locator": span, "evidenceSha256": sha256_bytes(quote.encode())}
