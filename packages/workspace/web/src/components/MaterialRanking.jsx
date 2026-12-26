import { ArrowLeft, ChevronRight, KeyRound } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { apiJson, jsonOptions } from "../api";
import { useTranslation } from "../i18n";
import { ModelAudience, validAudience, validGroups } from "./ModelAudience";

function checkAccess({ ranking, groups }) {
  if (!validGroups(groups) || !Number.isSafeInteger(ranking.revision) || ranking.revision < 0
      || typeof ranking.requiresReview !== "boolean" || !validAudience(ranking.audience, groups)) {
    throw new Error("model_access_invalid");
  }
}

export function MaterialRankingRow({ apiBase, onOpen, restoreFocus }) {
  const { t } = useTranslation();
  const [config, setConfig] = useState(null);
  const [failed, setFailed] = useState(false);
  const button = useRef(null);
  useEffect(() => {
    if (failed) return;
    const controller = new AbortController();
    apiJson(`${apiBase}/material-ranking`, { signal: controller.signal })
      .then(result => {
        if (controller.signal.aborted) return;
        checkAccess(result);
        setConfig(result);
      })
      .catch(() => { if (!controller.signal.aborted) setFailed(true); });
    return () => controller.abort();
  }, [apiBase, failed]);
  useEffect(() => {
    if (restoreFocus && (config || failed)) button.current?.focus();
  }, [config, failed, restoreFocus]);

  const ranking = config?.ranking;
  const value = !config ? t("agentChat.loading")
    : !config.bm25Enabled ? t("ranking.unavailable")
    : ranking.requiresReview ? t("modelSettings.reviewRequired")
    : ranking.enabled ? `BM25 + ${ranking.displayName || ranking.model}` : "BM25";
  return <button ref={button} type="button" className="modelRankingRow" disabled={!config && !failed}
    onClick={() => failed ? setFailed(false) : onOpen(config)}>
    <span>{t("ranking.title")}</span>{" "}
    <span>{failed ? <span role="alert">{t("ranking.retry")}</span> : value}<ChevronRight aria-hidden="true" /></span>
  </button>;
}

export function MaterialRankingEditor({ apiBase, config, onBack }) {
  const { t } = useTranslation();
  const [{ ranking, groups, bm25Enabled }, setSaved] = useState(config);
  const [audience, setAudience] = useState(ranking.audience);
  const [enabled, setEnabled] = useState(ranking.enabled);
  const [catalog, setCatalog] = useState(null);
  const [catalogError, setCatalogError] = useState(false);
  const [choice, setChoice] = useState(null);
  const [secret, setSecret] = useState("");
  const [pending, setPending] = useState("");
  const [feedback, setFeedback] = useState(null);
  const action = useRef(null);
  const back = useRef(null);

  useEffect(() => {
    back.current?.focus();
    return () => action.current?.abort();
  }, []);
  useEffect(() => {
    if (!bm25Enabled || catalog || catalogError) return;
    const controller = new AbortController();
    apiJson(`${apiBase}/decision-models`, { signal: controller.signal }).then(({ models }) => {
      if (!controller.signal.aborted) setCatalog(models);
    }).catch(() => { if (!controller.signal.aborted) setCatalogError(true); });
    return () => controller.abort();
  }, [apiBase, bm25Enabled, catalog, catalogError]);

  const models = (catalog || []).filter(item => item.credentialProviderId || item.providerId === "typesafe.default");
  const providers = new Map(models.map(item => [item.providerId, item.providerName]));
  const saved = models.find(item => item.providerId === ranking.providerId && item.model === ranking.model
    && item.credentialProviderId === ranking.credentialProviderId);
  const route = choice || saved || (ranking.providerId ? null : models.find(item => item.credentialProviderId) || models[0]);
  const available = models.filter(item => item.providerId === route?.providerId);
  const linked = route?.credentialProviderId;
  const stored = ranking.hasApiKey && route === saved;
  const valid = !enabled || (bm25Enabled && route && (linked || (secret ? secret.trim() : stored)));
  const accessChanged = audience.allMembers !== ranking.audience.allMembers
    || audience.groupIds.length !== ranking.audience.groupIds.length
    || audience.groupIds.some(id => !ranking.audience.groupIds.includes(id));
  const changed = enabled !== ranking.enabled || (enabled && (secret || route !== saved || accessChanged || ranking.requiresReview));
  const testPaused = ranking.requiresReview || (ranking.providerId && ranking.providerId !== route?.providerId);

  function select(next) {
    setChoice(next);
    setSecret("");
    setFeedback(null);
  }

  async function submit(test) {
    if (!valid || pending || (test && testPaused)) return;
    const controller = new AbortController();
    action.current = controller;
    setPending(test ? "test" : "save");
    setFeedback(null);
    const payload = { enabled, revision: ranking.revision };
    if (enabled) Object.assign(payload, {
      providerId: route.providerId, model: route.model, audience,
      credentialProviderId: linked || null, apiKey: linked ? null : secret || null,
    });
    try {
      const response = await apiJson(`${apiBase}/material-ranking${test ? "/test" : ""}`, {
        ...jsonOptions(test ? "POST" : "PUT", payload), signal: controller.signal,
      });
      if (controller.signal.aborted) return;
      if (test) {
        setFeedback(response.ok === true ? { key: "ranking.connected" } : { key: "ranking.testFailed", error: true });
      } else {
        checkAccess(response);
        setSaved(response);
        setAudience(response.ranking.audience);
        setEnabled(response.ranking.enabled);
        select(null);
        setFeedback({ key: "interface.saved" });
      }
    } catch (error) {
      if (controller.signal.aborted) return;
      if (test && error.status === 409 && error.message === "model_access_review_required") {
        setSaved(current => ({ ...current, ranking: { ...current.ranking, requiresReview: true } }));
        return;
      }
      if (error.message === "decision_credential_required") {
        setSaved(current => ({ ...current, ranking: { ...current.ranking, hasApiKey: false } }));
        setFeedback({ key: "ranking.keyRequired", error: true });
        return;
      }
      setFeedback({
        key: error.message === "model_access_invalid" ? "modelSettings.accessInvalid"
          : error.status === 409 ? "ranking.conflict" : test ? "ranking.testFailed" : "ranking.saveFailed", error: true,
      });
    } finally {
      if (!controller.signal.aborted) setPending("");
    }
  }

  return <>
    <header className="workspaceModelsHeading">
      <button type="button" ref={back} className="managementBack" onClick={onBack}
        disabled={pending === "save"} aria-label={t("interface.backToModels")}><ArrowLeft aria-hidden="true" /></button>
      <h1>{t("ranking.title")}</h1>
    </header>
    <div className="workspaceModelsEditorScroll">
      <fieldset className="settingsPanel workspaceModelsForm modelRankingForm" disabled={Boolean(pending)}>
        <div className="modelSettingRow"><span>{t("ranking.method")}</span>
          <select aria-label={t("ranking.method")} value={enabled ? "jev" : "bm25"} disabled={!bm25Enabled && !enabled} onChange={event => {
            setEnabled(event.target.value === "jev");
            select(null);
          }}>
            <option value="bm25">BM25</option>
            <option value="jev" disabled={!bm25Enabled || !models.length}>BM25 + Jev</option>
          </select>
        </div>
        {enabled && ranking.requiresReview && <p role="status" className="modelAccessReview">{t("modelSettings.reviewAccess")}</p>}
        {!bm25Enabled ? <p role="status">{t("ranking.bm25Disabled")}</p> : (
          catalogError ? <button type="button" className="workspaceModelsTest" onClick={() => setCatalogError(false)}>{t("ranking.retry")}</button>
          : !catalog ? <p role="status">{t("agentChat.loading")}</p>
          : !models.length ? (enabled && <p role="alert">{t("ranking.missingCredential")}</p>)
          : enabled && <>
            <div className="modelSettingRow"><span>{t("modelSettings.provider")}</span>
              <select aria-label={t("modelSettings.provider")} value={route?.providerId || ""} onChange={event => select(models.find(item => item.providerId === event.target.value))}>
                {!route && <option disabled value="">{t("ranking.missingCredential")}</option>}
                {Array.from(providers, ([id, name]) => <option key={id} value={id}>{name}</option>)}
              </select>
            </div>
            <div className="modelSettingRow"><span>{t("ranking.model")}</span>
              <select aria-label={t("ranking.model")} value={route?.model || ""} onChange={event => select(available.find(item => item.model === event.target.value))}>
                {!route && <option disabled value="">{t("ranking.unavailable")}</option>}
                {available.map(item => <option key={item.model} value={item.model}>{item.displayName}</option>)}
              </select>
            </div>
            {route && !linked && <label className="workspaceModelsField">
              <span>{t("interface.apiKey")}</span>
              <div className="workspaceModelsKeyInput"><KeyRound aria-hidden="true" />
                <input type="password" autoComplete="new-password" spellCheck={false} value={secret}
                  placeholder={t(stored ? "modelSettings.enterANewKeyToReplaceIt" : "modelSettings.enterApiKey")}
                  onChange={event => { setSecret(event.target.value); setFeedback(null); }} />
              </div>
            </label>}
            <ModelAudience label={t("modelSettings.rankingAccess")} groups={groups} value={audience}
              onChange={next => { setAudience(next); setFeedback(null); }} />
          </>
        )}
        {feedback && <p role={feedback.error ? "alert" : "status"}>{t(feedback.key)}</p>}
      </fieldset>
    </div>
    <footer className="workspaceModelsActions">
      {enabled && bm25Enabled && <button type="button" disabled={!valid || Boolean(pending) || Boolean(testPaused)} onClick={() => void submit(true)}>
        {t(pending === "test" ? "interface.testing" : "ranking.test")}
      </button>}
      <button type="button" className="is-primary" disabled={!changed || !valid || Boolean(pending)} onClick={() => void submit(false)}>
        {t(pending === "save" ? "modelSettings.saving" : "modelSettings.save")}
      </button>
    </footer>
  </>;
}
