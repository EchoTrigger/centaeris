import { useCallback, useEffect, useRef, useState } from "react";
import { apiJson, jsonOptions } from "../api";
import { useTranslation } from "../i18n";
import { confirmedImport, discoveredModels, discoveryError, importSelection, SELECTION_MAX } from "./modelDiscovery";
import { SettingsBack } from "./SettingsBack";

const PAGE_SIZE = 100;

function ModelChoice({ model, limits, disabled, onChange }) {
  const { t } = useTranslation();
  const incomplete = model.contextTokens === null || model.maxOutputTokens === null;
  function limit(key, label) {
    return <label className="workspaceModelsField"><span>{t(label)}</span>
      <input inputMode="numeric" required disabled={disabled} readOnly={model[key] !== null}
        value={model[key] ?? limits[key] ?? ""}
        onChange={event => onChange({ ...limits, [key]: event.target.value })} />
    </label>;
  }
  return <li>
    <label className="discoveryChoice">
      <input type="checkbox" checked={Boolean(limits)} disabled={disabled || model.configured}
        onChange={event => onChange(event.target.checked ? {} : null)} />
      <span>{model.displayName}{model.displayName !== model.modelName && <small>{model.modelName}</small>}</span>
      {model.configured && <small>{t("modelSettings.configured")}</small>}
    </label>
    {limits && incomplete && <fieldset className="workspaceModelsFormGrid" aria-label={model.modelName}>
      {limit("contextTokens", "interface.contextWindowTokens")}
      {limit("maxOutputTokens", "interface.maxOutputTokens")}
    </fieldset>}
  </li>;
}

export function ModelDiscoveryList({ apiBase, provider, source, onClose, onSaved }) {
  const { t } = useTranslation();
  const base = apiBase + "/model-providers/" + encodeURIComponent(provider.id);
  const pending = useRef(null);
  const retry = useRef(null);
  const back = useRef(null);
  const search = useRef(null);
  const [catalog, setCatalog] = useState(null);
  const [query, setQuery] = useState("");
  const [visible, setVisible] = useState(PAGE_SIZE);
  const [selected, setSelected] = useState(new Map());
  const [selectedOnly, setSelectedOnly] = useState(false);
  const [error, setError] = useState("");
  const [saving, setSaving] = useState(false);

  const discover = useCallback(async () => {
    const controller = new AbortController();
    pending.current = controller;
    const signal = controller.signal;
    setError("");
    setCatalog(null);
    setSelected(new Map());
    setQuery("");
    setVisible(PAGE_SIZE);
    setSelectedOnly(false);
    try {
      const result = await apiJson(base + "/discover", { ...jsonOptions("POST", { source }), signal });
      if (!signal.aborted) setCatalog(discoveredModels(result));
    } catch (reason) {
      if (signal.aborted) return;
      controller.abort();
      setError(discoveryError(reason, "modelDiscovery.unavailable"));
    } finally {
      if (pending.current === controller) pending.current = null;
    }
  }, [base, source]);

  useEffect(() => {
    void discover();
    return () => pending.current?.abort();
  }, [discover]);

  useEffect(() => {
    if (error) (retry.current ?? back.current)?.focus();
    else if (catalog?.length) search.current?.focus();
    else back.current?.focus();
  }, [catalog, error]);

  useEffect(() => {
    function escape(event) {
      if (event.key !== "Escape" || event.isComposing) return;
      event.preventDefault();
      event.stopImmediatePropagation();
      if (!saving) onClose();
    }
    window.addEventListener("keydown", escape, true);
    return () => window.removeEventListener("keydown", escape, true);
  }, [saving, onClose]);

  const term = query.trim().toLowerCase();
  const models = selectedOnly ? Array.from(selected.values(), item => item.model) : (catalog ?? []);
  const matches = term ? models.filter(model => model.modelName.toLowerCase().includes(term)
    || model.displayName.toLowerCase().includes(term)) : models;
  const items = Array.from(selected.values(), ({ model, limits }) => importSelection(model, limits));
  const invalid = items.indexOf(null);
  const ready = catalog && selected.size > 0 && invalid === -1 && !saving;

  function select(model, limits) {
    const next = new Map(selected);
    if (limits) next.set(model.modelName, { model, limits });
    else next.delete(model.modelName);
    if (!next.size) setSelectedOnly(false);
    setSelected(next);
  }

  async function save() {
    if (!ready || pending.current) return;
    const controller = new AbortController();
    pending.current = controller;
    setSaving(true);
    try {
      const result = await apiJson(base + "/import", {
        ...jsonOptions("POST", { models: items }), signal: controller.signal,
      });
      if (controller.signal.aborted) return;
      if (!confirmedImport(result, selected)) throw new Error("unconfirmed_import");
      await onSaved(result);
    } catch (reason) {
      if (controller.signal.aborted) return;
      setCatalog(null);
      setSelected(new Map());
      setSelectedOnly(false);
      setError(discoveryError(reason, "modelDiscovery.unconfirmed"));
      setSaving(false);
    } finally {
      if (pending.current === controller) pending.current = null;
    }
  }

  function filter(value, only) {
    setQuery(value);
    setSelectedOnly(only);
    setVisible(PAGE_SIZE);
  }

  const canRetry = error && error !== "modelDiscovery.notFound";
  return <>
    <header className="workspaceModelsHeading">
      <SettingsBack ref={back} label={t("interface.backToProvider", { name: provider.displayName })}
        disabled={saving} onClick={onClose} />
      <h1>{t(source === "catalog" ? "modelDiscovery.builtIn" : "modelDiscovery.title", { name: provider.displayName })}</h1>
    </header>
    {catalog?.length > 0 && <div className="discoverySearch">
      <div className="workspaceModelsField">
        <input type="search" ref={search} aria-label={t("models.search")} placeholder={t("models.search")} value={query}
          disabled={saving} onChange={event => filter(event.target.value, selectedOnly)} />
      </div>
      <small role="status">{t("models.count", { count: matches.length })}</small>
      {selected.size > 0 && <>
        <button type="button" className="workspaceModelsAddProvider" aria-pressed={selectedOnly} disabled={saving}
          onClick={() => filter("", !selectedOnly)}>{t(selectedOnly ? "modelDiscovery.all" : "modelDiscovery.selected", { count: selected.size })}</button>
        <button type="button" className="workspaceModelsAddProvider" disabled={saving}
          onClick={() => { setSelected(new Map()); filter("", false); search.current?.focus(); }}>{t("modelDiscovery.clear")}</button>
      </>}
    </div>}
    <div className="workspaceModelsEditorScroll" key={JSON.stringify([query, selectedOnly])}>
      {error && <p className="error" role="alert">{t(error)}</p>}
      {!catalog && !error && <p role="status">{t("agentChat.loading")}</p>}
      {catalog?.length === 0 && <p role="status">{t("modelDiscovery.empty")}</p>}
      {catalog?.length > 0 && !matches.length && <p role="status">{t("models.noSearchMatches")}</p>}
      {matches.length > 0 && <ul className="settingsPanel discoveryModels">
        {matches.slice(0, visible).map(model => <ModelChoice key={model.modelName} model={model}
          limits={selected.get(model.modelName)?.limits} disabled={saving || (selected.size === SELECTION_MAX && !selected.has(model.modelName))}
          onChange={limits => select(model, limits)} />)}
        {matches.length > visible && <li><button type="button" className="workspaceModelsAddProvider" disabled={saving}
          onClick={() => setVisible(visible + PAGE_SIZE)}>{t("space.showMore")}</button></li>}
      </ul>}
    </div>
    <footer className="workspaceModelsActions discoveryActions">
      {catalog && selected.size === SELECTION_MAX && <small role="status">{t("modelDiscovery.maximum", { count: SELECTION_MAX })}</small>}
      {catalog && selected.size > 0 && <small role="status">{invalid === -1 ? t("modelDiscovery.permissions")
        : t("modelDiscovery.limits", { name: Array.from(selected.keys())[invalid] })}</small>}
      <button type="button" disabled={saving} onClick={onClose}>{t("agentRunRow.cancel")}</button>
      {canRetry && <button ref={retry} type="button" className="is-primary" onClick={discover}>{t("workspaceResources.retry")}</button>}
      {catalog?.length > 0 && <button type="button" className="is-primary" disabled={!ready} onClick={save}>
        {saving ? t("modelSettings.saving") : t("modelDiscovery.import", { count: selected.size })}
      </button>}
    </footer>
  </>;
}
