"""Workspace answer references are selections from verified tool sources."""

import re


_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")
_QUOTE = re.compile(r"^(?: {0,3}>[ \t]?)+")
_TOKEN = re.compile(r"`+|\[\[cite:([^\[\]\r\n]*)\]\]|\[\[cite:[S0-9,]*\]?\Z")
_REFS = re.compile(r"S[1-9][0-9]*(?:,S[1-9][0-9]*)*")


def _markers(text):
    """Reserve [[cite:...]] in prose. Literal code examples are not evidence."""
    if "[[cite:" not in text:
        return
    offset = 0
    fence = None
    ticks = 0
    for line in text.splitlines(keepends=True):
        start = offset
        offset += len(line)
        content = _QUOTE.sub("", line)
        match = _FENCE.match(content)
        if fence:
            if match and match[1].startswith(fence) and not match[2].strip():
                fence = None
            continue
        if match:
            fence = match[1]
            ticks = 0
            continue
        if not content.strip() or content.startswith(("    ", "\t")):
            ticks = 0
            continue
        for token in _TOKEN.finditer(line):
            if token[0].startswith("`"):
                if not ticks:
                    ticks = len(token[0])
                elif len(token[0]) == ticks:
                    ticks = 0
            elif not ticks:
                yield start + token.start(), start + token.end(), token[1] or ""


def plain_answer(text):
    """Remove internal markup before copying text to non-citation consumers."""
    parts = []
    cursor = 0
    for start, end, _ in _markers(text):
        parts.append(text[cursor:start])
        cursor = end
    return "".join([*parts, text[cursor:]])


def answer_refs(final):
    if final is None or final.payload["payload"].get("status") != "done":
        return
    for _, _, group in _markers(final.payload["payload"]["modelMarkdown"]):
        if _REFS.fullmatch(group):
            yield from group.split(",")


def answer_binding(final, citations):
    if final is None or final.payload["payload"].get("status") != "done":
        return {"sourceSequence": None, "references": []}
    available = {c.citationRef: c.citationId for c in citations
                 if c.citationRef and c.sequence < final.sequence}
    selected = {}
    for ref in answer_refs(final):
        if ref in available and ref not in selected:
            selected[ref] = {"ref": ref, "citationId": available[ref], "number": len(selected) + 1}
    return {"sourceSequence": str(final.sequence), "references": list(selected.values())}
