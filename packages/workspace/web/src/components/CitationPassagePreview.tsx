import { Fragment } from "react";
import { useTranslation } from "../i18n";
import { locatorLabels } from "../chat/citationFiles";
import type { PassageLine } from "../chat/citationDetail";
import type { CitationPassage } from "../chat/citationSnapshot";

const chapter = /^第[一二三四五六七八九十百千〇零\d]+[章节]/;
const article = /^第[一二三四五六七八九十百千〇零\d]+条/;
const pageBreak = /^## Page (\d+)$/;

// Join Chinese typesetting wraps only for display. Offsets always address
// the original line, even where two clauses share a single line.
function paragraphs(lines: PassageLine[], title: string) {
  const groups: PassageLine[][] = [];
  let previous: PassageLine | undefined;
  for (const line of lines) {
    if (line.number === 1 && line.text === `# ${title}` && line.highlightStart === null) continue;
    if (!line.text.trim() && line.highlightStart === null) {
      previous = undefined;
      continue;
    }
    const wrap = previous && previous.number + 1 === line.number
      && !chapter.test(previous.text) && /[\p{Script=Han}，、]$/u.test(previous.text)
      && /^\p{Script=Han}/u.test(line.text) && !chapter.test(line.text) && !article.test(line.text);
    if (wrap) groups[groups.length - 1].push(line);
    else groups.push([line]);
    previous = line;
  }
  return groups;
}

function sourceText({ text, highlightStart, highlightEnd }: PassageLine) {
  if (highlightStart === null || highlightEnd === null) return text;
  return <>{text.slice(0, highlightStart)}<mark>{text.slice(highlightStart, highlightEnd)}</mark>{text.slice(highlightEnd)}</>;
}

export function CitationPassagePreview({ title, lines, passage }: {
  title: string; lines: PassageLine[]; passage: CitationPassage;
}) {
  const { t } = useTranslation();
  const location = locatorLabels(passage, t).join(" · ");
  return <article className="citationPassage" aria-label={location}>
    {paragraphs(lines, title).map(group => {
      const [first] = group;
      const page = first.highlightStart === null && first.text.match(pageBreak);
      if (page) return <div key={first.number} className="citationPageBreak">
        {t("answerSources.page", { start: Number(page[1]), end: Number(page[1]) })}
      </div>;
      const Tag = chapter.test(first.text) ? "h3" : "p";
      const last = group[group.length - 1];
      const range = first === last ? String(first.number) : `${first.number}–${last.number}`;
      return <Tag key={first.number} data-line={range}>
        {group.map(line => <Fragment key={line.number}>{sourceText(line)}</Fragment>)}
      </Tag>;
    })}
  </article>;
}
