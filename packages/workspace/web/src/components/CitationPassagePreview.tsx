import { useTranslation } from "../i18n";
import { locatorLabels } from "../chat/citationFiles";
import type { PassageLine } from "../chat/citationDetail";
import type { CitationPassage } from "../chat/citationSnapshot";

const chapter = /^第[一二三四五六七八九十百千〇零\d]+[章节]/;
const pageBreak = /^## Page (\d+)$/;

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
    {lines.map(line => {
      if (line.highlightStart === null) {
        if (!line.text.trim() || (line.number === 1 && line.text === `# ${title}`)) return null;
        const page = line.text.match(pageBreak);
        if (page) return <div key={line.number} className="citationPageBreak">
          {t("answerSources.page", { start: Number(page[1]), end: Number(page[1]) })}
        </div>;
      }
      const Tag = chapter.test(line.text) ? "h3" : "p";
      return <Tag key={line.number} data-line={line.number}>{sourceText(line)}</Tag>;
    })}
  </article>;
}
