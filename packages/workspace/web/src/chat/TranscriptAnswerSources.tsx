import { Fragment, useEffect, useId, useRef, useState } from "react";
import { useTranslation } from "../i18n";
import { FilePreviewCard } from "./FileLinkCard";
import type { ShowCitation } from "./citationDetail";
import { groupCitationFiles, locatorLabels, useCitationFiles } from "./citationFiles";
import type { CitationSummary } from "./citationSnapshot";

type Sources = Readonly<{ citations: readonly CitationSummary[]; onShowCitation: ShowCitation }>;

function AnswerSourceCards({ citations, onShowCitation }: Sources) {
  const { t } = useTranslation();
  const id = useId();
  const sectionRef = useRef<HTMLElement>(null);
  const [visible, setVisible] = useState(false);
  const files = groupCitationFiles(citations);
  const { results, loading, hasFailure, retry } = useCitationFiles(files, visible);
  useEffect(() => {
    if (typeof IntersectionObserver === "undefined") { setVisible(true); return; }
    const observer = new IntersectionObserver(entries => {
      if (entries.some(entry => entry.isIntersecting)) { setVisible(true); observer.disconnect(); }
    });
    if (sectionRef.current) observer.observe(sectionRef.current);
    return () => observer.disconnect();
  }, []);

  return <section className="workspaceAnswerSources" ref={sectionRef} aria-labelledby={`${id}-title`}>
    <p className="workspaceAnswerSourcesTitle" id={`${id}-title`}>{t("answerSources.attachments")}</p>
    <ul className="workspaceAnswerSourceList" aria-busy={loading}>
      {files.map(file => {
        const [first] = file;
        const result = results.get(first.citationId);
        const elementId = `${id}-${first.citationId}`;
        const description = !result ? t("answerSources.loading")
          : "error" in result ? t(`answerSources.${result.error}`)
            : <>{result.detail.originLabel}{locatorLabels(result.detail.locator, t).map(label => <Fragment key={label}>
              {" "}<span className="workspaceAnswerSourceLocator">· {label}</span>
            </Fragment>)}</>;
        const verified = result && "detail" in result ? result : undefined;
        return <li key={first.inputRef}>
          <FilePreviewCard id={elementId} filename={verified?.detail.displayName ?? first.displayName} description={description}
            onClick={verified ? () => onShowCitation(verified.citation, { elementId }, verified.detail, file) : undefined} />
        </li>;
      })}
    </ul>
    {hasFailure && !loading ? <button type="button" className="workspaceAnswerSourceRetry" onClick={retry}>{t("codePreview.retry")}</button> : null}
  </section>;
}

export function TranscriptAnswerSources({ citations, onShowCitation }: Sources) {
  return <AnswerSourceCards key={JSON.stringify(citations.map(citation => citation.citationId))}
    citations={citations} onShowCitation={onShowCitation} />;
}
