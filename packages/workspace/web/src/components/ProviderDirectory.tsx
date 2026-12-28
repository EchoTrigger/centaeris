import { ChevronRight } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { ApiError, apiJson, jsonOptions } from "../api";
import { useTranslation } from "../i18n";
import { ConfirmDialog } from "./ConfirmDialog";
import { CopyButton } from "./CopyButton";
import { endpoint, exact } from "./providerConfiguration";

type Directory = {
  revision: string;
  providerRevision: string;
  activationRevision: string;
  baseUrl: string;
  managed: boolean;
  hasToken: boolean;
  lastSyncAt: string | null;
  userCount: number;
  groupCount: number;
  linkedCount: number;
  unmatchedCount: number;
  conflictCount: number;
};
type Action = "rotate" | "revoke" | "enable" | "disable";
type Props = {
  provider: { id: string; enabled: boolean; revision: string };
  callbackBaseUrl: string;
  busy: boolean;
  setBusy: (value: boolean) => void;
  redirect: (url: string) => void;
  onProviderChanged: () => void;
};

function valid(data: Directory, expected: string) {
  const counts = ["userCount", "groupCount", "linkedCount", "unmatchedCount", "conflictCount"] as const;
  const revisions = ["revision", "providerRevision", "activationRevision"] as const;
  return exact(data, [...revisions, "baseUrl", "managed", "hasToken", "lastSyncAt", ...counts])
    && revisions.every(key => typeof data[key] === "string" && /^[a-f0-9]{64}$/.test(data[key]))
    && data.baseUrl === expected
    && typeof data.managed === "boolean" && typeof data.hasToken === "boolean"
    && (data.lastSyncAt === null || (typeof data.lastSyncAt === "string" && Number.isFinite(Date.parse(data.lastSyncAt))))
    && counts.every(key => Number.isSafeInteger(data[key]) && data[key] >= 0);
}

function providerChanged(reason: unknown) {
  return reason instanceof ApiError &&
    (reason.message === "identity_provider_changed" || reason.message === "sso_provider_changed"
      || (reason.status === 404 && reason.message === "directory_unavailable"));
}

function CopyField({ label, value, copy }: { label: string; value: string; copy: string }) {
  return <div className="directoryRow">
    <label><span>{label}</span>
      <input readOnly value={value} autoComplete="off" spellCheck={false} onFocus={e => e.currentTarget.select()}
        onKeyDown={e => { if (e.key === "Enter") e.preventDefault(); }} />
    </label>
    <CopyButton value={value} label={copy} />
  </div>;
}

export function ProviderDirectory(props: Props) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const [version, setVersion] = useState(0);
  return <details className="settingsDisclosure" onToggle={e => setOpen(e.currentTarget.open)}>
    <summary onClick={e => { if (props.busy) e.preventDefault(); }}>
      {t("directory.title")}<ChevronRight aria-hidden="true" />
    </summary>
    {open && <DirectorySettings key={version} {...props} refresh={() => setVersion(v => v + 1)} />}
  </details>;
}

function DirectorySettings({ provider, callbackBaseUrl, busy, setBusy, redirect, onProviderChanged, refresh }:
  Props & { refresh: () => void }) {
  const { t, i18n } = useTranslation();
  const [data, setData] = useState<Directory>();
  const [token, setToken] = useState<string | null>(null);
  const [confirm, setConfirm] = useState<Exclude<Action, "enable">>();
  const [error, setError] = useState("");
  const pending = useRef<AbortController | null>(null);
  const path = endpoint + "/" + provider.id + "/directory";
  const expected = new URL("/api/scim/v2", callbackBaseUrl).href;

  useEffect(() => {
    const controller = new AbortController();
    apiJson<Directory>(path, { signal: controller.signal, cache: "no-store" }).then(result => {
      if (controller.signal.aborted) return;
      if (!valid(result, expected)) throw new Error("directory_invalid");
      if (result.providerRevision !== provider.revision) onProviderChanged();
      else setData(result);
    }).catch(reason => {
      if (controller.signal.aborted) return;
      if (reason instanceof ApiError && reason.message === "superuser_required") redirect("/settings/security");
      else if (providerChanged(reason)) onProviderChanged();
      else setError("loadFailed");
    });
    return () => { controller.abort(); pending.current?.abort(); };
  }, [expected, onProviderChanged, path, provider.revision, redirect]);

  async function change(action: Action) {
    if (!data || busy || pending.current) return;
    const revision = action === "enable" ? data.activationRevision : data.revision;
    const controller = new AbortController();
    pending.current = controller;
    setBusy(true);
    setToken(null);
    try {
      const result = await apiJson<{ directory: Directory; token: string | null }>(path, {
        ...jsonOptions("POST", { action, revision }), signal: controller.signal, cache: "no-store",
      });
      if (controller.signal.aborted) return;
      if (!exact(result, ["directory", "token"]) || !valid(result.directory, expected)
        || (action === "rotate" ? typeof result.token !== "string" || !result.token.trim() : result.token !== null)
        || result.directory.managed !== (action === "enable" || (action !== "disable" && data.managed))
        || result.directory.hasToken !== (action === "rotate" || action === "enable")) {
        throw new Error("directory_update_invalid");
      }
      if (result.directory.providerRevision !== provider.revision) {
        onProviderChanged();
        return;
      }
      setData(result.directory);
      setToken(result.token);
    } catch (reason) {
      if (controller.signal.aborted) return;
      if (reason instanceof ApiError && reason.message === "superuser_required") redirect("/settings/security");
      else if (providerChanged(reason)) onProviderChanged();
      else {
        setData(undefined);
        setError(reason instanceof ApiError && reason.status === 409 ? "changed" : "updateFailed");
      }
    } finally {
      pending.current = null;
      if (!controller.signal.aborted) {
        setConfirm(undefined);
        setBusy(false);
      }
    }
  }

  if (error) return <div className="directoryRow">
    <span role="alert" className="error">{t("directory." + error)}</span>
    <button type="button" className="secondary settingsEditButton" onClick={refresh}>{t("agentRunRow.reload")}</button>
  </div>;
  if (!data) return <p role="status">{t("agentChat.loading")}</p>;
  const blocked = data.unmatchedCount > 0 || data.conflictCount > 0;
  const ready = provider.enabled && data.hasToken && data.userCount > 0 && !blocked;
  return <div className="directorySettings">
    <CopyField label={t("directory.address")} value={data.baseUrl} copy={t("developer.copyAddress")} />
    {token && <CopyField label={t("directory.token")} value={token} copy={t("directory.copyToken")} />}
    <div className="directoryRow">
      {!provider.enabled && <span>{t("directory.disabled")}</span>}
      {data.managed && !data.hasToken && <span>{t("directory.paused")}</span>}
      {provider.enabled && <button type="button" className="secondary settingsEditButton"
        onClick={() => data.hasToken ? setConfirm("rotate") : void change("rotate")}>
        {t(data.hasToken ? "directory.rotate" : "directory.generate")}</button>}
      {data.hasToken && <button type="button" className="secondary settingsEditButton"
        onClick={() => setConfirm("revoke")}>{t("directory.revoke")}</button>}
    </div>
    <div className="directoryRow">
      <span>{data.lastSyncAt ? t("directory.lastSync", { time: new Date(data.lastSyncAt).toLocaleString(i18n.resolvedLanguage) })
        : t("directory.never")}</span>
      <button className="secondary settingsEditButton" type="button" onClick={refresh}>{t("agentRunRow.reload")}</button>
    </div>
    <p>{t("directory.counts", { users: data.userCount, groups: data.groupCount, linked: data.linkedCount })}</p>
    {!data.managed && blocked && <p role="status">{t("directory.blocked", { unmatched: data.unmatchedCount, conflicts: data.conflictCount })}</p>}
    <div className="directoryRow">
      {data.managed ? <button type="button" className="secondary settingsEditButton"
        onClick={() => setConfirm("disable")}>{t("directory.disable")}</button> : <>
        <span>{t("directory.effect")}</span>
        <button type="button" className="secondary settingsEditButton"
          disabled={!ready} onClick={() => void change("enable")}>{t("directory.enable")}</button>
      </>}
    </div>
    {confirm && <ConfirmDialog open title={t("directory." + confirm + "Title")}
      message={t("directory." + confirm + "Effect")} confirmLabel={t("directory." + confirm)}
      busy={busy} onCancel={() => setConfirm(undefined)} onConfirm={() => void change(confirm)} />}
  </div>;
}
