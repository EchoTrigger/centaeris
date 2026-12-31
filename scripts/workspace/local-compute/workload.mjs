import { execFileSync } from 'node:child_process';
import { deepStrictEqual, ok } from 'node:assert/strict';

export const calculateCommand = temperature => String.raw`python3 -I -S - <<'PY'
import csv, json, zipfile
from pathlib import Path
from xml.etree import ElementTree

source = Path("input.xlsx")
amounts = {}
with zipfile.ZipFile(source) as book:
    workbook = ElementTree.fromstring(book.read("xl/workbook.xml"))
    for index, sheet in enumerate(workbook.findall("{*}sheets/{*}sheet"), 1):
        data = ElementTree.fromstring(book.read(f"xl/worksheets/sheet{index}.xml"))
        rows = data.findall("{*}sheetData/{*}row")
        amounts[sheet.attrib["name"]] = sum(
            int(cell.findtext("{*}v"))
            for row in rows[1:] for cell in row.findall("{*}c")
            if cell.attrib["r"] == "B" + row.attrib["r"]
        )

first, second = amounts.values()
with open("report-${temperature}.csv", "x", encoding="utf-8", newline="") as report:
    csv.writer(report, lineterminator="\n").writerows([["类别", "金额"], *amounts.items()])
Path("result-${temperature}.bin").write_bytes(source.read_bytes())
print(json.dumps(dict(amounts=amounts, total=first+second, difference=second-first)))
PY`;

export function verifyResult(inputBytes, csvBytes, binaryBytes) {
  ok(Buffer.from(inputBytes).equals(binaryBytes), 'Workbook bytes changed');
  const csv = new TextDecoder('utf-8', { fatal: true }).decode(csvBytes);
  deepStrictEqual(csv.replaceAll('\r\n', '\n'), '类别,金额\n材料费,435\n交通费,613\n');
  return { amounts: { 材料费: 435, 交通费: 613 }, total: 1048, difference: 178 };
}

// A reproducible fallback with the same rows when the original workbook is unavailable.
export function createWorkbook(python = 'python3') {
  return execFileSync(python, ['-I', '-S', '-'], { input: `
from io import BytesIO
import sys
from zipfile import ZipFile, ZipInfo

sheets = {
    "材料费": [("纸张", 240), ("封面", 125), ("装订待补", None), ("标签", 46),
              ("退回材料", -15), ("赠品", 0), ("文件夹", 39)],
    "交通费": [("班车", 380), ("地铁", 72), ("出租车待补", None), ("返程", 156),
              ("改签退差", -28), ("免费接驳", 0), ("短途车", 33)],
}
ns = "http://schemas.openxmlformats.org"
main = ns + "/spreadsheetml/2006/main"
rels = ns + "/officeDocument/2006/relationships"
mime = "application/vnd.openxmlformats-officedocument.spreadsheetml"
out = BytesIO()
with ZipFile(out, "w") as archive:
    def put(name, text):
        archive.writestr(ZipInfo(name), text.encode())

    def links(name, items):
        nodes = "".join(f'<Relationship Id="rId{i}" Type="{rels}/{kind}" Target="{target}"/>'
                        for i, (kind, target) in enumerate(items, 1))
        put(name, f'<Relationships xmlns="{ns}/package/2006/relationships">{nodes}</Relationships>')

    paths = [f"worksheets/sheet{i}.xml" for i in range(1, len(sheets)+1)]
    types = "".join(f'<Override PartName="/xl/{path}" ContentType="{mime}.worksheet+xml"/>' for path in paths)
    put("[Content_Types].xml", f'<Types xmlns="{ns}/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        f'<Override PartName="/xl/workbook.xml" ContentType="{mime}.sheet.main+xml"/>{types}</Types>')
    links("_rels/.rels", [("officeDocument", "xl/workbook.xml")])
    links("xl/_rels/workbook.xml.rels", [("worksheet", path) for path in paths])
    titles = "".join(f'<sheet name="{name}" sheetId="{i}" r:id="rId{i}"/>' for i, name in enumerate(sheets, 1))
    put("xl/workbook.xml", f'<workbook xmlns="{main}" xmlns:r="{rels}"><sheets>{titles}</sheets></workbook>')

    for path, entries in zip(paths, sheets.values()):
        rows = []
        for i, entry in enumerate([("项目", "金额"), *entries], 1):
            cells = "".join(f'<c r="{col}{i}" t="inlineStr"><is><t>{v}</t></is></c>' if isinstance(v, str)
                            else f'<c r="{col}{i}"><v>{v}</v></c>'
                            for col, v in zip("AB", entry) if v is not None)
            rows.append(f'<row r="{i}">{cells}</row>')
        put("xl/"+path, f'<worksheet xmlns="{main}"><sheetData>{"".join(rows)}</sheetData></worksheet>')
sys.stdout.buffer.write(out.getvalue())
` });
}
