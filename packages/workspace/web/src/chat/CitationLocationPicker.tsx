import { useTranslation } from "../i18n";
import type { CitationNavigation } from "./citationDetail";
import { citationLocationKey, locatorLabels, useCitationFiles } from "./citationFiles";
import type { CitationSummary } from "./citationSnapshot";

export function CitationLocationPicker({ navigation, currentId, onChange }: {
  navigation: CitationNavigation;
  currentId: string;
  onChange: (citation: CitationSummary) => void;
}) {
  const { t } = useTranslation();
  const files = navigation.citations.map(citation => [citation] as const);
  const { results, loading, hasFailure, retry } = useCitationFiles(files, true, navigation.initial);
  const locations = new Map<string, { citation: CitationSummary; label: string }>();
  for (const citation of navigation.citations) {
    const result = results.get(citation.citationId);
    if (!result || !("detail" in result)) continue;
    const key = citationLocationKey(result.detail.locator);
    if (!locations.has(key) || citation.citationId === currentId) {
      locations.set(key, { citation, label: locatorLabels(result.detail.locator, t).join(" · ") });
    }
  }
  const options = [...locations.values()];
  if (options.length < 2 && !loading && !hasFailure) return null;
  const selected = options.some(option => option.citation.citationId === currentId);
  return <div className="filePreviewLocations" aria-busy={loading}>
    <select aria-label={t("answerSources.location")} value={selected ? currentId : ""} onChange={event => {
      const option = options.find(({ citation }) => citation.citationId === event.currentTarget.value);
      if (option) onChange(option.citation);
    }}>
      {!selected ? <option value="" disabled>{t("answerSources.location")}</option> : null}
      {options.map(({ citation, label }) => <option key={citation.citationId} value={citation.citationId}>{label}</option>)}
    </select>
    {hasFailure && !loading ? <button type="button" onClick={retry}>{t("codePreview.retry")}</button> : null}
  </div>;
}
