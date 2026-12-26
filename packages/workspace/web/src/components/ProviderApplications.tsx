import { type ReactNode, useEffect, useRef, useState } from "react";
import { ApiError, apiJson, jsonOptions } from "../api";
import { useTranslation } from "../i18n";
import { endpoint } from "./providerConfiguration";

const path = endpoint + "/manage/applications";
const fields = ["id", "providerId", "providerName", "workspaceId", "workspaceName", "displayName",
  "loginName", "subjectHint", "createdAt", "expiresAt"] as const;
type Application = Record<typeof fields[number], string>;
type Provider = { id: string; displayName: string };

function isApplication(value: unknown): value is Application {
  if (!value || typeof value !== "object" || Object.keys(value).length !== fields.length) return false;
  const row = value as Application;
  return fields.every(key => typeof row[key] === "string")
    && /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/.test(row.id)
    && /^[a-z][a-z0-9_-]{0,63}$/.test(row.providerId) && !!row.providerName.trim() && !!row.workspaceId && !!row.workspaceName.trim()
    && !!(row.displayName.trim() || row.loginName.trim()) && /^••••.{0,4}$/su.test(row.subjectHint)
    && Date.parse(row.createdAt) < Date.parse(row.expiresAt);
}

export function ApplicantRow({ name, detail, workspace, source, children }: {
  name: string;
  detail: ReactNode;
  workspace: string;
  source: string;
  children: ReactNode;
}) {
  return <li className="settingsEditRow">
    <div className="providerApplicant">
      <span className="shWorkspaceMemberAvatar" aria-hidden="true">{Array.from(name)[0]}</span>
      <span><strong><bdi>{name}</bdi></strong><small>{detail}</small></span>
    </div>
    <div className="providerDestination">
      <bdi>{workspace}</bdi>
      <small><bdi>{source}</bdi></small>
    </div>
    <div className="providerDecisions">{children}</div>
  </li>;
}

export function ProviderApplications({ providers, redirect }: {
  providers: Provider[];
  redirect: (destination: string) => void;
}) {
  const { t } = useTranslation();
  const [rows, setRows] = useState<Application[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<"loadRequests" | "decisionFailed" | null>(null);
  const [notice, setNotice] = useState<"decided" | "expired" | null>(null);
  const pending = useRef<AbortController | null>(null);

  useEffect(() => () => pending.current?.abort(), []);
  useEffect(() => {
    let reading: AbortController | undefined;
    async function refresh() {
      if (document.hidden || reading || pending.current) return;
      const controller = new AbortController();
      reading = controller;
      try {
        const data = await apiJson<{ applications: unknown[] }>(path, { signal: controller.signal, cache: "no-store" });
        if (controller.signal.aborted || pending.current) return;
        const list = data?.applications;
        if (!Array.isArray(list) || Object.keys(data).length !== 1 || !list.every(isApplication)
          || new Set(list.map(row => row.id)).size !== list.length) {
          throw new Error("identity_applications_invalid");
        }
        setRows(list);
      } catch (reason) {
        if (controller.signal.aborted || pending.current) return;
        setRows([]);
        if (reason instanceof ApiError && reason.message === "superuser_required") redirect("/settings/security");
        else setError("loadRequests");
      } finally {
        reading = undefined;
      }
    }
    if (busy || error) return;
    void refresh();
    document.addEventListener("visibilitychange", refresh);
    const interval = window.setInterval(refresh, 20000);
    return () => {
      reading?.abort();
      document.removeEventListener("visibilitychange", refresh);
      window.clearInterval(interval);
    };
  }, [redirect, busy, error]);

  async function decide(row: Application, decision: "approve" | "reject") {
    if (pending.current) return;
    const controller = new AbortController();
    pending.current = controller;
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const result = await apiJson<{ ok: boolean }>(path + "/" + row.id + "/decision", {
        ...jsonOptions("POST", { decision }), signal: controller.signal,
      });
      if (controller.signal.aborted) return;
      if (result?.ok !== true || Object.keys(result).length !== 1) throw new Error("identity_decision_invalid");
      setRows(list => list.filter(item => item.id !== row.id));
      setNotice("decided");
    } catch (reason) {
      if (controller.signal.aborted) return;
      if (reason instanceof ApiError && reason.message === "superuser_required") {
        setRows([]);
        redirect("/settings/security");
      } else if (reason instanceof ApiError && (reason.status === 409 || reason.status === 404)) {
        setRows(list => list.filter(item => item.id !== row.id));
        setNotice("expired");
      } else {
        setRows([]);
        setError("decisionFailed");
      }
    } finally {
      pending.current = null;
      if (!controller.signal.aborted) setBusy(false);
    }
  }

  if (!rows.length && !error && !notice) return null;
  const names = new Map<string, Set<string>>();
  function register(id: string, label: string) {
    const key = label.trim();
    const ids = names.get(key) ?? new Set<string>();
    ids.add(id);
    names.set(key, ids);
  }
  for (const provider of providers) register(provider.id, provider.displayName);
  for (const row of rows) register(row.providerId, row.providerName);
  return <>
    {notice && <p role="status" className={notice === "decided" ? "srOnly" : "settingsEditNotice"}>
      {t("identityProviders." + notice)}
    </p>}
    {error && <div className="settingsEditRow">
      <p className="error" role="alert">{t("identityProviders." + error)}</p>
      <button type="button" className="secondary settingsEditButton" onClick={() => setError(null)}>{t("sso.retry")}</button>
    </div>}
    {!!rows.length && <section className="providerRequests" aria-labelledby="provider-requests-title" aria-busy={busy}>
      <h2 id="provider-requests-title">{t("identityProviders.pending")} <span>{rows.length}</span></h2>
      <ul className="settingsPanel settingsListPanel">
        {rows.map(row => {
          const name = row.displayName || row.loginName;
          const source = row.providerName;
          const duplicate = (names.get(source.trim())?.size ?? 0) > 1;
          const login = row.loginName !== name ? row.loginName : "";
          return <ApplicantRow key={row.id} name={name} workspace={row.workspaceName}
            source={duplicate ? source + " (" + row.providerId + ")" : source}
            detail={<>{login && <><bdi>{login}</bdi> · </>}<bdi>{row.subjectHint}</bdi></>}>
            <button type="button" disabled={busy} className="shPrimaryButton"
              aria-label={t("identityProviders.approve") + " " + name}
              onClick={() => void decide(row, "approve")}>{t("identityProviders.approve")}</button>
            <button type="button" disabled={busy} className="secondary settingsEditButton"
              aria-label={t("identityProviders.reject") + " " + name}
              onClick={() => void decide(row, "reject")}>{t("identityProviders.reject")}</button>
          </ApplicantRow>;
        })}
      </ul>
    </section>}
  </>;
}
