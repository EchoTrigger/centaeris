import { useCallback, useEffect, useRef, useState } from "react";
import { apiJson, jsonOptions } from "../api";
import { useTranslation } from "../i18n";
import { ModelAudience, validGroups } from "./ModelAudience";
import { confirmedImport, discoveredModels, discoveryError, importSelection, SELECTION_MAX } from "./modelDiscovery";
import { WorkspaceDialog } from "./WorkspaceDialog";

const PAGE_SIZE = 100;
const nobody = { allMembers: false, groupIds: [] };
const initialAccess = { chat: nobody, title: nobody };

function ModelChoice({ model, limits, disabled, onChange }) {
  const { t } = useTranslation();
  const incomplete = model.contextTokens === null || model.maxOutputTokens === null;
  function limit(key, label) {
    return <label>{t(label)}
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

export function ModelDiscoveryDialog({ apiBase, provider, onClose, onSaved }) {
  const { t } = useTranslation();
  const base = apiBase + "/model-providers/" + encodeURIComponent(provider.id);
  const pending = useRef(null);
  const retry = useRef(null);
  const cancel = useRef(null);
  const [catalog, setCatalog] = useState(null);
  const [query, setQuery] = useState("");
  const [visible, setVisible] = useState(PAGE_SIZE);
  const [selected, setSelected] = useState(new Map());
  const [access, setAccess] = useState(initialAccess);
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
    setAccess(initialAccess);
    try {
      const [result, permissions] = await Promise.all([
        apiJson(base + "/discover", { ...jsonOptions("POST", {}), signal }),
        apiJson(apiBase + "/models", { signal }),
      ]);
      if (signal.aborted) return;
      if (!validGroups(permissions?.groups)) setError("workspaceGroupsRoute.accessLoadFailed");
      else setCatalog({ models: discoveredModels(result), groups: permissions.groups });
    } catch (reason) {
      if (signal.aborted) return;
      controller.abort();
      setError(discoveryError(reason, "modelDiscovery.unavailable"));
    } finally {
      if (pending.current === controller) pending.current = null;
    }
  }, [apiBase, base]);

  useEffect(() => {
    void discover();
    return () => pending.current?.abort();
  }, [discover]);

  useEffect(() => {
    if (error) retry.current?.focus();
  }, [error]);

  const term = query.trim().toLowerCase();
  const models = catalog?.models ?? [];
  const matches = term ? models.filter(model => model.modelName.toLowerCase().includes(term)
    || model.displayName.toLowerCase().includes(term)) : models;
  const items = Array.from(selected.values(), ({ model, limits }) => importSelection(model, limits));
  const invalid = items.indexOf(null);
  const ready = catalog && selected.size > 0 && invalid === -1 && !saving;

  function select(model, limits) {
    const next = new Map(selected);
    if (limits) next.set(model.modelName, { model, limits });
    else next.delete(model.modelName);
    if (!next.size) setAccess(initialAccess);
    setSelected(next);
  }

  async function save(event) {
    event.preventDefault();
    if (!ready || pending.current) return;
    const controller = new AbortController();
    pending.current = controller;
    setSaving(true);
    try {
      const result = await apiJson(base + "/import", {
        ...jsonOptions("POST", { models: items, access }), signal: controller.signal,
      });
      if (controller.signal.aborted) return;
      if (!confirmedImport(result, selected)) throw new Error("unconfirmed_import");
      await onSaved(result);
    } catch (reason) {
      if (controller.signal.aborted) return;
      setCatalog(null);
      setError(discoveryError(reason, "modelDiscovery.unconfirmed"));
      setSaving(false);
    } finally {
      if (pending.current === controller) pending.current = null;
    }
  }

  function audience(key, label) {
    return <ModelAudience label={t(label)} groups={catalog.groups} disabled={saving} value={access[key]}
      onChange={value => setAccess({ ...access, [key]: value })} />;
  }

  return <WorkspaceDialog wide className="settingsEditDialog modelPermissionsDialog modelDiscoveryDialog"
    title={t("modelDiscovery.title", { name: provider.displayName })} error={error && t(error)}
    busy={saving} onClose={onClose}>
    <form onSubmit={save}>
      {!catalog && !error && <p role="status">{t("agentChat.loading")}</p>}
      {catalog && !models.length && <p role="status">{t("modelDiscovery.empty")}</p>}
      {models.length > 0 && <>
        <div className="discoverySearch">
          <input type="search" aria-label={t("models.search")} placeholder={t("models.search")} value={query}
            onKeyDown={event => { if (event.key === "Enter") event.preventDefault(); }}
            disabled={saving} onChange={event => { setQuery(event.target.value); setVisible(PAGE_SIZE); }} />
          <small role="status">{t("models.count", { count: matches.length })}</small>
        </div>
        {!matches.length && <small>{t("models.noSearchMatches")}</small>}
        <ul className="discoveryModels">
          {matches.slice(0, visible).map(model => <ModelChoice key={model.modelName} model={model}
            limits={selected.get(model.modelName)?.limits} disabled={saving || (selected.size === SELECTION_MAX && !selected.has(model.modelName))}
            onChange={limits => select(model, limits)} />)}
          {matches.length > visible && <li><button type="button" disabled={saving}
            onClick={() => setVisible(visible + PAGE_SIZE)}>{t("space.showMore")}</button></li>}
        </ul>
        {selected.size === SELECTION_MAX && <small role="status">{t("modelDiscovery.maximum", { count: SELECTION_MAX })}</small>}
        {invalid !== -1 && <small role="status">{t("modelDiscovery.limits", { name: Array.from(selected.keys())[invalid] })}</small>}
        {selected.size > 0 && <div className="workspaceModelsFormGrid">
          {audience("chat", "workspaceGroupsRoute.chatAccess")}
          {audience("title", "workspaceGroupsRoute.titleAccess")}
        </div>}
      </>}
      <footer>
        {models.length > 0 && <small role="status">{t("modelDiscovery.selected", { count: selected.size })}</small>}
        <button ref={cancel} type="button" disabled={saving} onClick={onClose}>{t("agentRunRow.cancel")}</button>
        {error && <button ref={retry} type="button" className="isPrimary"
          onClick={() => { cancel.current.focus(); void discover(); }}>{t("modelDiscovery.fetch")}</button>}
        {models.length > 0 && <button type="submit" className="isPrimary" disabled={!ready}>
          {t(saving ? "modelSettings.saving" : "modelSettings.save")}
        </button>}
      </footer>
    </form>
  </WorkspaceDialog>;
}
