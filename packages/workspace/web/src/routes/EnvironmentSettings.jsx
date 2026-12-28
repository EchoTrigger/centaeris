import { useCallback, useEffect, useRef, useState } from "react";
import { apiJson, jsonOptions } from "../api";
import { useTranslation } from "../i18n";
import "./environmentSettings.css";

const POLICY_KEYS = ["network", "sandboxStatus", "revision"];

function readPolicy(value) {
  if (!value || typeof value !== "object" || Array.isArray(value)
    || Object.keys(value).length !== POLICY_KEYS.length
    || !POLICY_KEYS.every(key => Object.hasOwn(value, key))
    || !["disabled", "publicInternet"].includes(value.network)
    || !["available", "unavailable", "unknown"].includes(value.sandboxStatus)
    || !Number.isSafeInteger(value.revision) || value.revision <= 0) {
    throw new Error("environment_settings_invalid");
  }
  return value;
}

function initialState(url) {
  return { url, policy: null, network: "disabled", busy: true, error: "", saved: false };
}

export default function EnvironmentSettings({ workspace }) {
  const { t } = useTranslation();
  const url = `/api/workspaces/${encodeURIComponent(workspace.id)}/environment-settings`;
  const [state, setState] = useState(() => initialState(url));
  const requestRef = useRef(null);
  const current = state.url === url ? state : initialState(url);
  const { policy, network, busy, error, saved } = current;
  const disabled = busy || policy === null;

  const load = useCallback(async () => {
    requestRef.current?.abort();
    const controller = new AbortController();
    requestRef.current = controller;
    setState(initialState(url));
    try {
      const value = readPolicy(await apiJson(url, { signal: controller.signal }));
      if (!controller.signal.aborted && requestRef.current === controller) {
        setState({ ...initialState(url), policy: value, network: value.network, busy: false });
      }
    } catch {
      if (!controller.signal.aborted && requestRef.current === controller) {
        setState(previous => ({ ...previous, busy: false, error: "loadError" }));
      }
    }
  }, [url]);
  useEffect(() => { void load(); return () => requestRef.current?.abort(); }, [load]);

  function change(checked) {
    if (disabled) return;
    setState(previous => ({ ...previous, network: checked ? "publicInternet" : "disabled", saved: false, error: "" }));
  }

  async function save(event) {
    event.preventDefault();
    if (disabled) return;
    requestRef.current?.abort();
    const controller = new AbortController();
    requestRef.current = controller;
    setState(previous => ({ ...previous, busy: true, error: "", saved: false }));
    try {
      const value = readPolicy(await apiJson(url, { ...jsonOptions("PATCH", { network }), signal: controller.signal }));
      if (!controller.signal.aborted && requestRef.current === controller) {
        setState(previous => ({ ...previous, policy: value, network: value.network, saved: true }));
      }
    } catch {
      if (controller.signal.aborted || requestRef.current !== controller) return;
      try {
        const value = readPolicy(await apiJson(url, { signal: controller.signal }));
        if (!controller.signal.aborted && requestRef.current === controller) {
          setState(previous => ({ ...previous, policy: value, network: value.network, error: "saveUnconfirmed" }));
        }
      } catch {
        if (!controller.signal.aborted && requestRef.current === controller) {
          setState(previous => ({ ...previous, policy: null, error: "loadError" }));
        }
      }
    } finally {
      if (!controller.signal.aborted && requestRef.current === controller) setState(previous => ({ ...previous, busy: false }));
    }
  }

  return <div className="preferenceSettings">
    <header className="settingsPageHeading"><h1>{t("environmentSettings.title")}</h1></header>
    <section className="settingsPanel environmentSettings">
      <form className="environmentSettingsForm" onSubmit={save}>
        <label className="preferenceRow">
          <span><strong>{t("environmentSettings.internet")}</strong></span>
          <input type="checkbox" role="switch" aria-label={t("environmentSettings.internet")} checked={network === "publicInternet"} disabled={disabled} onChange={event => change(event.target.checked)} />
        </label>
        <div className="preferenceRow environmentSandboxStatus">
          <span><strong>{t("environmentSettings.sandboxStatus")}</strong></span>
          <span>{t(`environmentSettings.${policy?.sandboxStatus ?? "unknown"}`)}</span>
        </div>
        <button className="secondary" type="submit" disabled={disabled}>{t("environmentSettings.save")}</button>
      </form>
      {error ? <p role="alert">{t(`environmentSettings.${error}`)}</p> : null}
      {error === "loadError" ? <button className="secondary" type="button" onClick={load} disabled={busy}>{t("environmentSettings.retry")}</button> : null}
      {saved ? <p role="status">{t("environmentSettings.saved")}</p> : null}
    </section>
  </div>;
}
