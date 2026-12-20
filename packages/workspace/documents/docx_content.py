"""Check DOCX rendering against source text and annotate matching PDF text."""

import re
import shutil
import unicodedata
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from xml.parsers import expat
from zipfile import BadZipFile, ZipFile


DOCUMENT = "word/document.xml"
W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
STRICT = "{http://purl.oclc.org/ooxml/wordprocessingml/main}"
MAX_XML_BYTES = 64 * 1024 * 1024
MAX_PACKAGE_BYTES = 256 * 1024 * 1024
ANCHOR = 12
# Signal a sustained loss of at least one normal search window, ignoring
# incidental differences caused by page breaks, fields and punctuation.
MISSING_RUN = 36
# A floating table of short cells may not contain a single full paragraph
# anchor. Require a sustained gap across at least eight packed groups.
TABLE_MISSING_RUN = 8
# Two nonempty header cells give even a very short table a stable lookup key.
TABLE_PREFIX = 2


class CoverageLoss(Exception):
    pass


class _Tree(ET.TreeBuilder):
    def doctype(self, *args):
        raise ValueError("Document types are not allowed")

    def start(self, tag, attrs):
        if tag.startswith(STRICT):
            tag = W + tag[len(STRICT):]
            attrs = {k.replace(STRICT, W): v for k, v in attrs.items()}
        return super().start(tag, attrs)


def _xml(package, name):
    if package.getinfo(name).file_size > MAX_XML_BYTES:
        raise ValueError("DOCX part exceeds XML byte limit")
    return ET.fromstring(package.read(name), parser=ET.XMLParser(target=_Tree()))


def _enabled(node):
    return node is not None and node.get(W + "val", "1") not in ("off", "false", "0")


def _hidden(node):
    return any(_enabled(node.find(f"{W}rPr/{W}{key}")) for key in ("vanish", "webHidden", "specVanish"))


def _outline(node):
    level = node.find(f"{W}pPr/{W}outlineLvl")
    if level is not None and level.get(W + "val") in ("0", "1", "2", "3", "4", "5"):
        return 1 + int(level.get(W + "val"))
    return None


def _style(node, kind):
    style = node.find(f"{W}{kind}Pr/{W}{kind}Style")
    return style.get(W + "val") if style is not None else None


def _normal(text):
    return "".join(c for c in unicodedata.normalize("NFKC", text).casefold() if c.isalnum())


def _compact(text):
    return "".join(text.split())


@dataclass
class Document:
    anchors: list[str] = field(default_factory=list)
    table_anchors: list[list[str]] = field(default_factory=list)
    headings: dict[str, int] = field(default_factory=dict)
    tables: dict[str, list] = field(default_factory=dict)
    floating: bool = False

    @classmethod
    def load(cls, path: Path):
        document = cls()
        hidden, levels = set(), {}
        with ZipFile(path) as package:
            if package.namelist().count(DOCUMENT) != 1:
                raise ValueError("Expected a single DOCX document part")
            if "word/styles.xml" in package.namelist():
                for style in _xml(package, "word/styles.xml").findall(W + "style"):
                    name = style.get(W + "styleId")
                    if _hidden(style):
                        hidden.add(name)
                    if level := _outline(style):
                        levels[name] = level
            root = _xml(package, DOCUMENT)
        # XML supplies only anchors and boundaries. Neither rejected revisions nor
        # hidden run text are substituted into the rendered page.
        def excluded(node):
            if node.tag == W + "r":
                return _hidden(node) or _style(node, "r") in hidden
            if node.tag == W + "p":
                return _style(node, "p") in hidden
            return node.tag in (W + "del", W + "moveFrom")

        for parent in root.iter():
            if len(parent):
                parent[:] = [node for node in parent if not excluded(node)]
        titles = {}
        for p in root.iter(W + "p"):
            text = "".join(t.text or "" for t in p.iter(W + "t"))
            normalized = _normal(text)
            document.anchors.extend(normalized[i:i + ANCHOR] for i in range(0, len(normalized) - ANCHOR + 1, ANCHOR))
            name = _style(p, "p")
            level = _outline(p) or levels.get(name)
            if not level and (match := re.fullmatch(r"Heading\s*([1-6])", name or "", re.I)):
                level = int(match[1])
            if normalized:
                key = _compact(text)
                if key in titles and titles[key] != level:
                    level = None
                titles[key] = level
        # If the same text also occurs as prose or at another level we
        # cannot infer which rendering corresponds to which source paragraph.
        document.headings = {title: level for title, level in titles.items() if level}
        for table in root.iter(W + "tbl"):
            if table.find(f"{W}tblPr/{W}tblpPr") is not None:
                document.floating = True
                short = []
                for p in table.iter(W + "p"):
                    value = _normal("".join(t.text or "" for t in p.iter(W + "t")))
                    if len(value) < ANCHOR:
                        short.append(value)
                    else:
                        document._short_run(short)
                        short.clear()
                document._short_run(short)
            if table.find(f".//{W}tbl") is not None:
                continue
            rows = [[_compact("".join(t.text or "" for t in cell.iter(W + "t")))
                     for cell in row.findall(W + "tc")] for row in table.findall(W + "tr")]
            if len(rows) < 2 or len(rows[0]) < 2 or any(len(row) != len(rows[0]) for row in rows):
                continue
            key = "".join("".join(row) for row in rows)
            if key and all(rows[0]) and all(any(row) for row in rows):
                document.tables.setdefault(key[:TABLE_PREFIX], []).append((key, rows))
        return document

    def _short_run(self, parts):
        text = "".join(parts)
        if len(text) >= TABLE_MISSING_RUN * ANCHOR:
            self.table_anchors.append([text[i:i + ANCHOR] for i in range(0, len(text) - ANCHOR + 1, ANCHOR)])

    def check(self, pages):
        pending = set(self.anchors)
        for anchors in self.table_anchors:
            pending.update(anchors)
        tail = ""
        for page in pages:
            if pending:
                body = tail + _normal(page["text"])
                for i in range(len(body) - ANCHOR + 1):
                    pending.discard(body[i:i + ANCHOR])
                tail = body[1 - ANCHOR:]
            yield page
        for anchors in [self.anchors, *self.table_anchors]:
            threshold = MISSING_RUN if anchors is self.anchors else TABLE_MISSING_RUN
            gap = 0
            for anchor in anchors:
                gap = gap + 1 if anchor in pending else 0
                if gap >= threshold:
                    raise CoverageLoss

    def annotate_pages(self, pages, max_bytes):
        # Buffer at most one page's byte budget of adjacent native text.
        # Non-native pages, large tables and ambiguous splits stay unchanged.
        native = []
        size = 0

        def flush():
            text = "\n\f\n".join(item["text"] for item in native)
            annotated = self.annotate(text).split("\n\f\n")
            yield from zip(native, annotated, strict=True)
            native.clear()

        for page in self.check(pages):
            text = page["text"]
            eligible = page["route"] == "pdfNative" and "\f" not in text
            length = len(text.encode()) + 3
            if native and (not eligible or size + length > max_bytes):
                yield from flush()
                size = 0
            if not eligible:
                yield page, text
            elif not self.tables:
                yield page, self.annotate(text)
            else:
                native.append(page)
                size += length
        if native:
            yield from flush()

    def annotate(self, text):
        if not self.headings and not self.tables:
            return text
        lines = text.split("\n")
        compact = [_compact(line) for line in lines]
        body = "".join(compact)
        ends = {}
        offset = 0
        for n, line in enumerate(compact):
            offset += len(line)
            if line:
                ends[offset] = n + 1
        output = []
        offset = i = 0
        while i < len(lines):
            for key, rows in self.tables.get(body[offset:offset + TABLE_PREFIX], ()):
                end = ends.get(offset + len(key))
                if end and compact[i] and body.startswith(key, offset):
                    source = "\n".join(lines[i:end])
                    rendered = _pipe_table(rows, source)
                    if not rendered:
                        continue
                    output.extend(rendered)
                    i = end
                    offset += len(key)
                    break
            else:
                level = self.headings.get(compact[i])
                output.append(("#" * level + " " if level else "") + lines[i])
                offset += len(compact[i])
                i += 1
        return "\n".join(output)


def _pipe_table(rows, text):
    # Retain the rendered whitespace inside cells, even if Word wrapped a row.
    chars = iter(re.finditer(r"\S", text))
    result = []
    previous = 0
    for n, row in enumerate(rows):
        cells = []
        first = True
        for key in row:
            value = ""
            if key:
                start = next(chars).start()
                gap = text[previous:start]
                if "\f" in gap:
                    if not first or gap.count("\f") != 1:
                        return None
                    result.append("\f")
                end = start + 1
                for _ in key[1:]:
                    end = next(chars).end()
                if "\f" in text[start:end]:
                    return None
                value = text[start:end].replace("\n", " ").replace("|", r"\|")
                previous = end
                first = False
            cells.append(value)
        result.append("| " + " | ".join(cells) + " |")
        if n == 0:
            result.append("| " + " | ".join(["---"] * len(cells)) + " |")
    return result


def _inline_tables(xml):
    # Keep namespace declarations, including prefixes referenced by mc:Ignorable.
    # Re-serializing the tree can discard those declarations.
    parser = expat.ParserCreate(namespace_separator="}")
    parts = []
    cursor = 0

    def start(name, attrs):
        nonlocal cursor
        if "{" + name not in (W + "tblpPr", STRICT + "tblpPr"):
            return
        pos = parser.CurrentByteIndex
        match = re.compile(rb"""<(?:[^>"']|"[^"]*"|'[^']*')*?>""").match(xml, pos)
        if not match:
            raise ValueError("Unsupported table position")
        parts.append(xml[cursor:pos])
        cursor = match.end()
        if not match[0].endswith(b"/>"):
            close = re.compile(rb"\s*</[^>]+>").match(xml, cursor)
            if not close:
                raise ValueError("Unsupported table position")
            cursor = close.end()

    parser.StartElementHandler = start
    parser.Parse(xml, True)
    parts.append(xml[cursor:])
    return b"".join(parts)


def inline_copy(source, target):
    with ZipFile(source) as original, ZipFile(target, "x") as copy:
        if sum(info.file_size for info in original.infolist()) > MAX_PACKAGE_BYTES:
            raise ValueError("DOCX repair exceeds the package limit")
        for info in original.infolist():
            if info.filename == DOCUMENT:
                copy.writestr(info.filename, _inline_tables(original.read(info)))
            else:
                with original.open(info) as src, copy.open(info.filename, "w") as dst:
                    shutil.copyfileobj(src, dst)


INVALID_PACKAGE = (BadZipFile, KeyError, ValueError, OSError, ET.ParseError, expat.ExpatError)
