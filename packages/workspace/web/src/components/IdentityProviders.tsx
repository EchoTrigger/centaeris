import { useEffect, useRef, useState } from "react";
import { ApiError, apiJson, clearCsrfToken, jsonOptions } from "../api";
import { useTranslation } from "../i18n";
import { clearWorkspaceIdentityCache } from "../shell/workspaceIdentityCache";
import { ConfirmDialog } from "./ConfirmDialog";
import { ProviderApplications } from "./ProviderApplications";
import { ProviderEditor } from "./ProviderEditor";
import { type Protocol, endpoint, isProtocol } from "./providerConfiguration";

type Provider = {
  id: string;
  displayName: string;
  protocol: Protocol;
  enabled: boolean;
  isCurrentLogin: boolean;
  revision: string;
};

function isProvider(value: unknown): value is Provider {
  if (!value || typeof value !== "object") return false;
  const item = value as Record<string, unknown>;
  return Object.keys(item).length === 6 && typeof item.id === "string" && /^[a-z][a-z0-9_-]{0,63}$/.test(item.id)
    && typeof item.displayName === "string" && !!item.displayName.trim()
    && isProtocol(item.protocol)
    && typeof item.enabled === "boolean" && typeof item.isCurrentLogin === "boolean"
    && (!item.isCurrentLogin || item.enabled)
    && typeof item.revision === "string" && /^[a-f0-9]{64}$/.test(item.revision);
}

function leaveSettings(url: string) {
  window.location.replace(url);
}

export function IdentityProviders({ redirect = leaveSettings }: { redirect?: (url: string) => void }) {
  const { t } = useTranslation();
  const [providers, setProviders] = useState<Provider[] | null>(null);
  const [target, setTarget] = useState<Provider | null>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<"loadFailed" | "changed" | "updateFailed" | "unavailableClient" | null>(null);
  const [reload, setReload] = useState(0);
  const [editor, setEditor] = useState<Provider | "new" | null>(null);
  const openerId = useRef<string | null>(null);
  const [notice, setNotice] = useState(() => {
    const query = new URLSearchParams(window.location.search);
    if (query.has("ssoError")) return "trialFailed";
    return query.get("ssoNotice") === "verified" ? "verified" : "";
  });

  useEffect(() => {
    if (notice !== "verified" && notice !== "trialFailed") return;
    const url = new URL(window.location.href);
    url.searchParams.delete("ssoError");
    url.searchParams.delete("ssoNotice");
    window.history.replaceState(window.history.state, "", url);
  }, [notice]);

  function edit(item: Provider | "new") {
    setError(null);
    setNotice("");
    openerId.current = item === "new" ? "" : item.id;
    setEditor(item);
  }

  function restoreFocus(button: HTMLButtonElement | null, id = "") {
    if (!button || openerId.current === null) return;
    if (openerId.current === id || (!id && !providers?.some(item => item.id === openerId.current))) {
      openerId.current = null;
      button.focus();
    }
  }

  function reloadProviders() {
    setProviders(null);
    setError(null);
    setReload(value => value + 1);
  }

  function cancelEditor(stale: boolean) {
    setEditor(null);
    if (stale) reloadProviders();
  }

  function saved(result: unknown, id: string) {
    if (!result || typeof result !== "object" || Object.keys(result).length !== 2
      || !("provider" in result) || !isProvider(result.provider) || result.provider.id !== id
      || !("signedOut" in result) || typeof result.signedOut !== "boolean") {
      throw new Error("provider_update_invalid");
    }
    if (result.signedOut) {
      clearWorkspaceIdentityCache();
      clearCsrfToken();
      redirect("/login");
      return;
    }
    const item = result.provider;
    setProviders(list => !list ? null : editor === "new" ? [...list, item]
      : list.map(old => old.id === id ? item : old));
    setEditor(null);
    setNotice("saved");
  }

  // biome-ignore lint/correctness/useExhaustiveDependencies(reload): Explicit retry after a failed read or a version conflict.
  useEffect(() => {
    const controller = new AbortController();
    apiJson<{ providers: unknown[] }>(endpoint, { signal: controller.signal, cache: "no-store" }).then(data => {
      if (controller.signal.aborted) return;
      const list = data?.providers;
      if (!Array.isArray(list) || Object.keys(data).length !== 1 || !list.every(isProvider)
        || new Set(list.map(item => item.id)).size !== list.length) throw new Error("provider_list_invalid");
      setProviders(list);
    }).catch(reason => {
      if (controller.signal.aborted) return;
      if (reason instanceof ApiError && reason.message === "superuser_required") redirect("/settings/security");
      else setError("loadFailed");
    });
    return () => controller.abort();
  }, [redirect, reload]);

  async function change(provider: Provider) {
    if (saving) return;
    setSaving(true);
    setNotice("");
    setError(null);
    try {
      const enabled = !provider.enabled;
      const result = await apiJson<{ provider: unknown; signedOut: boolean }>(endpoint + "/" + provider.id,
        jsonOptions("PATCH", { enabled, revision: provider.revision }));
      if (!result || Object.keys(result).length !== 2 || !isProvider(result.provider)
        || result.provider.id !== provider.id || result.provider.enabled !== enabled
        || typeof result.signedOut !== "boolean") throw new Error("provider_update_invalid");
      if (result.signedOut) {
        clearWorkspaceIdentityCache();
        clearCsrfToken();
        redirect("/login");
        return;
      }
      const next = result.provider;
      setProviders(list => list?.map(item => item.id === next.id ? next : item) ?? null);
      setTarget(null);
    } catch (reason) {
      if (reason instanceof ApiError && reason.message === "superuser_required") {
        redirect("/settings/security");
        return;
      }
      if (reason instanceof ApiError && (reason.status === 409 || reason.status === 404)) {
        setTarget(null);
        setProviders(null);
        setError("changed");
      } else {
        if (reason instanceof ApiError && reason.status === 401) setTarget(null);
        setError(reason instanceof ApiError &&
          ["identity_provider_secret_unavailable", "identity_provider_endpoint_untrusted"].includes(reason.message)
          ? "unavailableClient" : "updateFailed");
      }
    } finally {
      setSaving(false);
    }
  }

  function providerName(item: Provider) {
    const name = item.displayName.trim();
    const repeated = providers?.some(other => other.id !== item.id && other.displayName.trim() === name);
    return repeated ? name + " (" + item.id + ")" : name;
  }

  if (editor) return <ProviderEditor title={editor === "new" ? t("identityProviders.add") : providerName(editor)}
    target={editor === "new" ? null : editor} redirect={redirect} cancel={cancelEditor} saved={saved} />;

  const problem = error && t("identityProviders." + error);
  return <div className="preferenceSettings">
    <header className="settingsPageHeading providerHeading">
      <h1>{t("identityProviders.title")}</h1>
      {providers && <button ref={restoreFocus} type="button" className="shPrimaryButton" disabled={saving}
        onClick={() => edit("new")}>{t("identityProviders.add")}</button>}
    </header>
    {notice && <p className={notice === "trialFailed" ? "error" : "success"}
      role={notice === "trialFailed" ? "alert" : "status"}>
      {notice === "saved" ? t("interface.saved") : t("identityProviders." + notice)}
    </p>}
    <div className="settingsPanel settingsListPanel identityProviders" aria-busy={saving}>
      {!providers && !error && <p className="settingsEditNotice" role="status">{t("agentChat.loading")}</p>}
      {providers?.length === 0 && <p className="settingsEditNotice">{t("identityProviders.empty")}</p>}
      {providers?.map(item => <div key={item.id} className="settingsEditRow">
        <span>{providerName(item)}</span>
        <button ref={button => restoreFocus(button, item.id)} type="button" className="secondary settingsEditButton" disabled={saving}
          aria-label={t("identityProviders.configure") + " " + providerName(item)}
          onClick={() => edit(item)}>{t("identityProviders.configure")}</button>
        <button type="button" className="secondary settingsEditButton" disabled={saving}
          aria-label={t(item.enabled ? "pluginSettings.disable" : "pluginSettings.enable") + " " + providerName(item)}
          onClick={() => {
            setError(null);
            if (item.enabled) setTarget(item);
            else void change(item);
          }}>{t(item.enabled ? "pluginSettings.disable" : "pluginSettings.enable")}</button>
      </div>)}
      {!target && problem && <div className="settingsEditRow">
        <p className="error" role="alert">{problem}</p>
        {!providers && <button className="secondary settingsEditButton" type="button" onClick={reloadProviders}>
          {t(error === "changed" ? "agentRunRow.reload" : "sso.retry")}</button>}
      </div>}
    </div>
    {providers && <ProviderApplications key={providers.map(p => p.revision).join(":")}
      providers={providers} redirect={redirect} />}
    <ConfirmDialog open={!!target} title={t("identityProviders.confirm", { name: target && providerName(target) })}
      message={t(target?.isCurrentLogin ? "identityProviders.currentEffect" : "identityProviders.effect")}
      confirmLabel={t("pluginSettings.disable")} error={problem || ""} busy={saving}
      onConfirm={() => target && void change(target)} onCancel={() => { setTarget(null); setError(null); }} />
  </div>;
}
