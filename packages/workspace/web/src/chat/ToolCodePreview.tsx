import { memo, useMemo } from "react";
import { CodeText, useCodeSyntax } from "./markdown/CodeBlock";
import type { SyntaxRange } from "./markdown/highlight";
import { codePreviewLanguage } from "./codePreviewFormats.mjs";

type Line = { number: number | null; text: string; change?: "added" | "removed" };

// Keep large patches scrollable without a React subtree for every line/token.
const MAX_DIFF_ROWS = 2000;
const MAX_DIFF_CHARS = 512 * 1024;

export function toolLanguage(path: string) {
  return /\.(md|markdown)$/i.test(path) ? "markdown" : codePreviewLanguage(path);
}

// A preview can stop halfway through a hunk. Preserve the raw text when the
// declared ranges do not match, including binary replacements and truncation.
function diffLines(diff: string): Line[] | null {
  if (diff.length > MAX_DIFF_CHARS) return null;
  const rows = diff.replace(/\r\n/g, "\n").replace(/\n$/, "").split("\n", MAX_DIFF_ROWS + 3);
  if (rows.length > MAX_DIFF_ROWS + 2) return null;
  const [before, after, ...body] = rows;
  if (!before.startsWith("--- ") || !after?.startsWith("+++ ")) return null;
  const lines: Line[] = [];
  let oldLine = 0, newLine = 0, oldLeft = 0, newLeft = 0;
  for (const row of body) {
    const hunk = /^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@/.exec(row);
    if (hunk) {
      if (oldLeft || newLeft) return null;
      if (lines.length) lines.push({ number: null, text: "⋮" });
      oldLine = Number(hunk[1]);
      newLine = Number(hunk[3]);
      oldLeft = Number(hunk[2] ?? 1);
      newLeft = Number(hunk[4] ?? 1);
      continue;
    }
    if (row === "\\ No newline at end of file") {
      lines.push({ number: null, text: row });
      continue;
    }
    const prefix = row[0];
    if (!["+", "-", " "].includes(prefix)) return null;
    const number = prefix === "-" ? oldLine : newLine;
    if (!Number.isSafeInteger(number) || number < 1) return null;
    if (prefix !== "+") { oldLine++; oldLeft--; }
    if (prefix !== "-") { newLine++; newLeft--; }
    if (oldLeft < 0 || newLeft < 0) return null;
    lines.push({ number, text: row.slice(1), change: prefix === "+" ? "added" : prefix === "-" ? "removed" : undefined });
  }
  return lines.length && !oldLeft && !newLeft ? lines : null;
}

function splitSyntax(lines: Line[], ranges: readonly SyntaxRange[]) {
  let start = 0, index = 0;
  return lines.map(line => {
    const end = start + line.text.length;
    const tokens: SyntaxRange[] = [];
    while (index < ranges.length && ranges[index].to <= start) index++;
    for (let i = index; i < ranges.length && ranges[i].from < end; i++) {
      const { from, to, className } = ranges[i];
      tokens.push({ from: Math.max(0, from - start), to: Math.min(end, to) - start, className });
    }
    start = end + 1;
    return tokens;
  });
}

export const ToolCodePreview = memo(function ToolCodePreview({ content, language, startLine }: {
  content: string; language: string | null; startLine?: number;
}) {
  const lines = useMemo(() => startLine === undefined ? diffLines(content)
    : content.replace(/\r\n/g, "\n").replace(/\n$/, "").split("\n").map((text, i): Line => ({ number: startLine + i, text })),
  [content, startLine]);
  const code = useMemo(() => lines?.map(line => line.text).join("\n") ?? "", [lines]);
  const syntax = useCodeSyntax(code, code.length <= 32768 ? language : null);
  const tokens = useMemo(() => lines && splitSyntax(lines, syntax), [lines, syntax]);
  if (!lines || !tokens) return <pre className="toolRawDiff">{content}</pre>;
  return <div className="workspaceToolExcerpt markdownCode">
    {lines.map((line, i) => <div key={i} className="toolCodeLine" data-change={line.change}>
      <span aria-hidden="true">{line.number}</span>
      <code><CodeText code={line.text} ranges={tokens[i]} /></code>
    </div>)}
  </div>;
});
