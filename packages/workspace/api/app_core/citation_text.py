"""Map a citation in the normalized text body to lines in its original file."""

from codecs import getincrementaldecoder
from unicodedata import category

from django.core.files.storage import default_storage


NATIVE_TEXT_TYPES = {"text/plain", "text/markdown"}


def native_text_body_lines(manifest, locator):
    # The document processor wraps a native text file in one synthetic page.
    # Exact reads may cite the wrapper itself; those still need the canonical preview.
    pages = manifest.get("pages", [])
    if len(pages) != 1 or locator.get("kind") != "textSpan":
        return None
    page = pages[0]
    if page["pageText"]["route"] != "nativeText":
        return None
    first, last = page["canonicalStartLine"], page["canonicalEndLine"]
    start, end = locator["startLine"], locator["endLine"]
    if first <= start <= end <= last:
        return start - first + 1, end - first + 1
    return None


def original_text_line_offset(storage_key):
    # Native normalization preserves interior line breaks, but strips whitespace
    # around the body and ignores control/format characters other than LF and TAB.
    # Only the original's leading offset is needed; don't load its entire body.
    decoder = getincrementaldecoder("utf-8")()
    offset = 0
    previous_cr = False
    with default_storage.open(storage_key, "rb") as original:
        while chunk := original.read(8192):
            for character in decoder.decode(chunk):
                if character == "\r" or (character == "\n" and not previous_cr):
                    offset += 1
                elif not character.isspace() and not category(character).startswith("C"):
                    return offset
                previous_cr = character == "\r"
        decoder.decode(b"", final=True)
    return offset
