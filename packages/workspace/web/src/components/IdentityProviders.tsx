import { useEffect, useState } from "react";
import { ApiError, apiJson, clearCsrfToken, jsonOptions } from "../api";
import { useTranslation } from "../i18n";
import { clearWorkspaceIdentityCache } from "../shell/workspaceIdentityCache";
import { ConfirmDialog } from "./ConfirmDialog";

type Provider = {
  id: string;
  displayName: string;
  protocol: string;
  enabled: boolean;
  isCurrentLogin: boolean;
  revision: string;
};

const endpoint = "/api/admin/identity-providers";

function isProvider(value: unknown): value is Provider {
  if (!value || typeof value !== "object") return false;
  const item = value as Record<string, unknown>;
  return Object.keys(item).length === 6 && typeof item.id === "string" && /^[a-z][a-z0-9_-]{0,63}$/.test(item.id)
    && typeof item.displayName === "string" && !!item.displayName.trim()
    && typeof item.protocol === "string" && !!item.protocol.trim()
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
  const [error, setError] = useState<"loadFailed" | "changed" | "updateFailed" | null>(null);
  const [reload, setReload] = useState(0);

  // biome-ignore lint/correctness/useExhaustiveDependencies(reload): Explicit retry after a failed read or a version conflict.
  useEffect(() => {
    const controller = new AbortController();
    apiJson<{ providers: unknown[] }>(endpoint, { signal: controller.signal }).then(data => {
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
        setError("updateFailed");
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

  const problem = error && t("identityProviders." + error);
  return <div className="preferenceSettings">
    <header className="settingsPageHeading"><h1>{t("identityProviders.title")}</h1></header>
    <div className="settingsPanel settingsListPanel identityProviders" aria-busy={saving}>
      {!providers && !error && <p className="settingsEditNotice" role="status">{t("agentChat.loading")}</p>}
      {providers?.length === 0 && <p className="settingsEditNotice">{t("identityProviders.empty")}</p>}
      {providers?.map(item => <div key={item.id} className="settingsEditRow">
        <span>{providerName(item)}</span>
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
        {!providers && <button className="secondary settingsEditButton" type="button" onClick={() => {
          setError(null);
          setReload(value => value + 1);
        }}>{t(error === "changed" ? "agentRunRow.reload" : "sso.retry")}</button>}
      </div>}
    </div>
    <ConfirmDialog open={!!target} title={t("identityProviders.confirm", { name: target && providerName(target) })}
      message={t(target?.isCurrentLogin ? "identityProviders.currentEffect" : "identityProviders.effect")}
      confirmLabel={t("pluginSettings.disable")} error={problem || ""} busy={saving}
      onConfirm={() => target && void change(target)} onCancel={() => { setTarget(null); setError(null); }} />
  </div>;
}
