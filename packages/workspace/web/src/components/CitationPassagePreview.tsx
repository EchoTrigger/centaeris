import { Fragment } from "react";
import { useTranslation } from "../i18n";
import { locatorLabels } from "../chat/citationFiles";
import type { PreviewLine } from "../chat/citationDetail";
import type { CitationPassage } from "../chat/citationSnapshot";

const chapter = /^第[一二三四五六七八九十百千〇零\d]+[章节]/;
const item = /^(?:第[一二三四五六七八九十百千〇零\d]+条|[一二三四五六七八九十百千〇零\d]+、)/;
const pageBreak = /^## Page (\d+)$/;

// Join Chinese typesetting wraps only for display. Offsets always address
// the original line, even where two clauses share a single line.
function paragraphs(lines: PreviewLine[], title: string) {
  const groups: PreviewLine[][] = [];
  let previous: PreviewLine | undefined;
  for (const line of lines) {
    if (line.number === 1 && line.text === `# ${title}` && !line.highlights.length) continue;
    if (!line.text.trim() && !line.highlights.length) {
      previous = undefined;
      continue;
    }
    const wrap = previous && previous.number + 1 === line.number
      && !chapter.test(previous.text) && /[\p{Script=Han}，、]$/u.test(previous.text)
      && /^\p{Script=Han}/u.test(line.text) && !chapter.test(line.text) && !item.test(line.text);
    if (wrap) groups[groups.length - 1].push(line);
    else groups.push([line]);
    previous = line;
  }
  return groups;
}

function sourceText({ number, text, highlights }: PreviewLine) {
  if (!highlights.length) return text;
  const parts = [];
  let offset = 0;
  for (const [start, end] of [...highlights].sort(([a], [b]) => a - b)) {
    if (end <= offset) continue;
    parts.push(text.slice(offset, start), <mark key={end}>{text.slice(Math.max(start, offset), end)}</mark>);
    offset = end;
  }
  return <Fragment key={number}>{parts}{text.slice(offset)}</Fragment>;
}

export function CitationPassagePreview({ title, lines, passage }: {
  title: string; lines: PreviewLine[]; passage: CitationPassage;
}) {
  const { t } = useTranslation();
  const location = locatorLabels(passage, t).join(" · ");
  return <article className="citationPassage" aria-label={location}>
    {paragraphs(lines, title).map(group => {
      const [first] = group;
      const page = !first.highlights.length && first.text.match(pageBreak);
      if (page) return <div key={first.number} className="citationPageBreak">
        {t("answerSources.page", { start: Number(page[1]), end: Number(page[1]) })}
      </div>;
      const Tag = chapter.test(first.text) ? "h3" : "p";
      return <Tag key={first.number}>{group.map(sourceText)}</Tag>;
    })}
  </article>;
}
