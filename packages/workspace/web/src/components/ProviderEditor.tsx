import { ChevronRight } from "lucide-react";
import { Fragment, useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import { ApiError, apiJson, jsonOptions } from "../api";
import { useTranslation } from "../i18n";
import { authorizationUrl } from "./externalSignIn";
import { ProviderDirectory } from "./ProviderDirectory";
import { SettingsBack } from "./SettingsBack";
import {
  type Catalog, type Configuration, type Protocol, endpoint, isProtocol, loadConfiguration, protocols, validAttributes,
} from "./providerConfiguration";

type Target = { id: string; revision: string; protocol: Protocol; enabled: boolean } | null;
type EditorProps = {
  title: string;
  target: Target;
  cancel: (stale: boolean) => void;
  saved: (result: unknown, id: string) => void;
  redirect: (url: string) => void;
};

function message(error: unknown) {
  if (!(error instanceof ApiError)) return "updateFailed";
  switch (error.message) {
    case "identity_provider_connection_failed": return "connectionFailed";
    case "identity_provider_changed":
    case "sso_provider_not_found": return "changed";
    case "identity_provider_namespace_conflict": return "namespaceConflict";
    case "identity_provider_secret_unavailable":
    case "identity_provider_endpoint_untrusted": return "unavailableClient";
    case "identity_provider_workspace_invalid": return "workspaceInvalid";
    case "identity_provider_configuration_invalid":
    case "identity_provider_request_invalid": return "invalid";
    default: return "updateFailed";
  }
}

export function ProviderEditor(props: EditorProps) {
  const { t } = useTranslation();
  const [catalog, setCatalog] = useState<Catalog>();
  const [failure, setFailure] = useState(false);
  const [busy, setBusy] = useState(false);
  const [stale, setStale] = useState(false);
  const markStale = useCallback(() => setStale(true), []);
  const heading = useRef<HTMLHeadingElement>(null);
  const { redirect, target, cancel, title } = props;
  useEffect(() => { heading.current?.focus(); }, []);
  useEffect(() => {
    const controller = new AbortController();
    loadConfiguration(controller.signal).then(data => {
      if (!controller.signal.aborted) setCatalog(data);
    }).catch(error => {
      if (controller.signal.aborted) return;
      if (error instanceof ApiError && error.message === "superuser_required") redirect("/settings/security");
      else setFailure(true);
    });
    return () => controller.abort();
  }, [redirect]);
  const entry = catalog?.providers.find(item => item.id === target?.id);
  const changed = !!catalog && !!target && (entry?.revision !== target.revision
    || (!!entry?.configuration && (entry.configuration.protocol ?? "oauth2") !== target.protocol));
  const close = () => cancel(changed || stale);
  return <div className="preferenceSettings">
    <SettingsBack label={t("identityProviders.back")} onClick={close} disabled={busy} />
    <header className="settingsPageHeading"><h1 ref={heading} tabIndex={-1}>{title}</h1></header>
    <div className="settingsPanel settingsListPanel identityProviders">
      {failure || changed ? <div className="settingsEditRow">
        <p className="error" role="alert">{t(failure ? "identityProviders.loadFailed" : "identityProviders.changed")}</p>
        <button type="button" className="secondary settingsEditButton" onClick={close}>{t("agentRunRow.cancel")}</button>
      </div> : !catalog ? <p role="status">{t("agentChat.loading")}</p>
        : <ProviderForm catalog={catalog} existing={entry?.configuration} target={target} redirect={redirect}
          saved={props.saved} close={close} busy={busy} setBusy={setBusy} stale={stale} markStale={markStale} />}
    </div>
  </div>;
}

function ProviderForm({ catalog, existing, target, close, redirect, saved, busy, setBusy, stale, markStale }:
  Pick<EditorProps, "target" | "redirect" | "saved"> & {
  catalog: Catalog;
  existing?: Configuration | null;
  close: () => void;
  busy: boolean;
  setBusy: (value: boolean) => void;
  stale: boolean;
  markStale: () => void;
}) {
  const { t } = useTranslation();
  const [id, setId] = useState(target?.id ?? "");
  const [protocol, setProtocol] = useState<Protocol>(target?.protocol ?? "oidc");
  const [reference, setReference] = useState(existing?.clientSecretRef ?? "");
  const [provisioningMode, setProvisioningMode] = useState<Configuration["provisioningMode"]>(
    existing?.provisioningMode ?? "linkOnly");
  const [workspaceIds, setWorkspaceIds] = useState(() =>
    catalog.workspaces.filter(w => existing?.workspaceIds.includes(w.id)).map(w => w.id));
  const [targetId, setTargetId] = useState(existing?.targetWorkspaceId ?? "");
  const eligible = catalog.workspaces.filter(w => workspaceIds.includes(w.id));
  const targetWorkspaceId = provisioningMode === "linkOnly" ? null : targetId;
  const [status, setStatus] = useState<string>();
  const [error, setError] = useState<string>();
  const [dirty, setDirty] = useState(false);
  const problem = stale ? "changed" : error;
  const pending = useRef<AbortController | null>(null);
  useEffect(() => () => pending.current?.abort(), []);
  const deployment = existing === null;
  const clients = catalog.secretRefs.filter(c => (c.protocol ?? "oauth2") === protocol);
  const client = clients.find(c => c.name === reference);
  const tokens = existing && "scope" in existing ? existing : undefined;
  const validId = /^[a-z][a-z0-9_-]{0,63}$/.test(id);
  const available = !deployment && clients.length > 0 && catalog.workspaces.length > 0;

  function selectWorkspace(id: string, checked: boolean) {
    const next = checked ? [...workspaceIds, id] : workspaceIds.filter(value => value !== id);
    setWorkspaceIds(next);
    if (!checked && id === targetId) setTargetId("");
    if (checked && next.length === 1) setTargetId(id);
  }

  async function submit(element: HTMLFormElement, action: "save" | "test-login" | "test-connection") {
    if (busy || pending.current) return;
    const body: Record<string, unknown> = { id, revision: target?.revision ?? null };
    if (action === "test-login") {
      if (!target || dirty) return;
    } else {
      if (!client || !available || !validId) return;
      const form = new FormData(element);
      const field = (key: string) => String(form.get(key) ?? "").trim();
      if (!workspaceIds.length) {
        setError("workspaceInvalid");
        return;
      }
      if (targetWorkspaceId !== null && !workspaceIds.includes(targetWorkspaceId)) {
        setError("targetRequired");
        return;
      }
      const allowedAttributes = field("allowedAttributes").split(/[\s,，]+/).filter(Boolean);
      if (!validAttributes(allowedAttributes)) {
        setError("invalidAttributes");
        return;
      }
      const { name, ...binding } = client;
      const common = {
        clientSecretRef: name, displayName: field("displayName"), workspaceIds, provisioningMode, targetWorkspaceId,
        displayNameField: field("displayNameField"), allowedAttributes, showLoginButton: form.has("showLoginButton"),
        sessionLifetimeSeconds: field("lifetime") ? Number(field("lifetime")) : null,
      };
      let configuration: Configuration;
      if (binding.protocol === "cas") {
        if ([common.displayNameField, ...allowedAttributes].some(path => path.includes("."))) {
          setError("flatAttributes");
          return;
        }
        const casVersion = field("casVersion");
        if (casVersion !== "2.0" && casVersion !== "3.0") {
          setError("invalid");
          return;
        }
        configuration = { ...common, ...binding, casVersion } as const;
      } else if (binding.protocol === "saml") {
        configuration = { ...common, ...binding };
      } else {
        const options = {
          ...common, scope: field("scope"),
          tokenEndpointAuthMethod: field("tokenEndpointAuthMethod") === "client_secret_post"
            ? "client_secret_post" : "client_secret_basic",
        } as const;
        configuration = binding.protocol === "oidc" ? { ...binding, ...options }
          : { ...binding, ...options, subjectField: field("subjectField") };
      }
      body.configuration = configuration;
    }
    const controller = new AbortController();
    pending.current = controller;
    setBusy(true);
    setError(undefined);
    setStatus(undefined);
    try {
      const result = await apiJson<unknown>(endpoint + "/manage/" + action, {
        ...jsonOptions("POST", body), signal: controller.signal,
      });
      if (controller.signal.aborted) return;
      if (action === "test-login") {
        redirect(authorizationUrl(result));
      } else if (action === "test-connection") {
        if (!result || typeof result !== "object" || Object.keys(result).length !== 1
          || !("ok" in result) || result.ok !== true) throw new Error("provider_test_invalid");
        setStatus("connected");
      } else {
        saved(result, id);
      }
    } catch (reason) {
      if (controller.signal.aborted) return;
      if (reason instanceof ApiError && reason.message === "superuser_required") redirect("/settings/security");
      else {
        const code = message(reason);
        if (target && code === "changed") markStale();
        else setError(code);
      }
    } finally {
      pending.current = null;
      if (!controller.signal.aborted) setBusy(false);
    }
  }

  return <form className="providerForm" aria-busy={busy} onSubmit={(event: FormEvent<HTMLFormElement>) => {
      event.preventDefault();
      if (dirty) void submit(event.currentTarget, "save");
    }}
    onChange={() => { setDirty(true); setError(undefined); setStatus(undefined); }}>
    <fieldset disabled={busy}>
      {deployment ? <p className="settingsEditNotice">{t("identityProviders.managed")}</p> : <>
        <label><span>{t("identityProviders.protocol")}</span>
          <select value={protocol} disabled={!!target} onChange={event => {
            const next = event.target.value;
            if (!isProtocol(next)) return;
            setProtocol(next);
            setReference("");
          }}>
            {Object.entries(protocols).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
          </select>
        </label>
        {protocol === "cas" && <label><span>{t("identityProviders.casVersion")}</span>
          <select name="casVersion" defaultValue={existing?.protocol === "cas" ? existing.casVersion : "3.0"}>
            <option value="3.0">3.0</option>
            <option value="2.0">2.0</option>
          </select>
        </label>}
        <label><span>{t("identityProviders.name")}</span>
          <input name="displayName" defaultValue={existing?.displayName} maxLength={160} required />
        </label>
        <label><span>{t("identityProviders.id")}</span>
          <input value={id} onChange={e => setId(e.target.value)} maxLength={64}
            pattern="[a-z][a-z0-9_\-]{0,63}" readOnly={!!target} autoCapitalize="none" required />
        </label>
      </>}
      {validId && <>
        <label><span>{t("identityProviders.signInUrl")}</span>
          <input readOnly value={new URL("/login/" + id, catalog.callbackBaseUrl).href}
            onFocus={e => e.currentTarget.select()} />
        </label>
        <label><span>{t("identityProviders.callback")}</span>
          <input readOnly value={catalog.callbackBaseUrl + id + "/callback"} onFocus={e => e.currentTarget.select()} />
        </label>
        {protocol === "saml" && <label><span>{t("identityProviders.metadata")}</span>
          <input readOnly value={catalog.callbackBaseUrl + id + "/metadata"} onFocus={e => e.currentTarget.select()} />
        </label>}
      </>}
      {!deployment && <>
        <label><span>{t("identityProviders.client." + protocol)}</span>
          <select value={reference} onChange={e => setReference(e.target.value)} required>
            <option value="" disabled>{t("identityProviders.chooseClient")}</option>
            {reference && !client && <option disabled value={reference}>{reference}</option>}
            {clients.map(c => <option key={c.name} value={c.name}>{c.name}</option>)}
          </select>
        </label>
        {(!clients.length || (reference && !client)) &&
          <p className="settingsEditNotice">{t(!clients.length ? "identityProviders.noClients" : "identityProviders.unavailableClient")}</p>}
        {protocol === "oauth2" && <label><span>{t("identityProviders.subject")}</span>
          <input name="subjectField" defaultValue={existing && "subjectField" in existing ? existing.subjectField : ""} required />
        </label>}
        <fieldset className="providerWorkspaces">
          <legend>{t("identityProviders.workspaces")}</legend>
          {catalog.workspaces.map(w => <label key={w.id}>
            <input type="checkbox" name="workspaceIds" value={w.id} checked={workspaceIds.includes(w.id)}
              onChange={event => selectWorkspace(w.id, event.target.checked)} />
            {w.name}
          </label>)}
          {!catalog.workspaces.length && <p className="settingsEditNotice">{t("identityProviders.noWorkspaces")}</p>}
        </fieldset>
        <label><span>{t("identityProviders.joinMode")}</span>
          <select value={provisioningMode} onChange={event => {
            const next = event.target.value;
            if (next !== "automatic" && next !== "approval" && next !== "linkOnly") return;
            setProvisioningMode(next);
            if (eligible.length === 1) setTargetId(eligible[0].id);
          }}>
            <option value="linkOnly">{t("identityProviders.linkOnly")}</option>
            <option value="automatic">{t("identityProviders.automatic")}</option>
            <option value="approval">{t("identityProviders.approval")}</option>
          </select>
        </label>
        {provisioningMode !== "linkOnly" && <label><span>{t("identityProviders.joinWorkspace")}</span>
          <select required value={eligible.some(w => w.id === targetId) ? targetId : ""}
            onChange={event => setTargetId(event.target.value)}>
            <option disabled value="">{t("identityProviders.targetRequired")}</option>
            {eligible.map(w => <option key={w.id} value={w.id}>{w.name}</option>)}
          </select>
        </label>}
        <label className="providerShow"><input type="checkbox" name="showLoginButton" defaultChecked={existing?.showLoginButton ?? true} />
          {t("identityProviders.show")}
        </label>
        <details className="settingsDisclosure">
          <summary>{t("identityProviders.advanced")}<ChevronRight aria-hidden="true" /></summary>
          <label><span>{t("identityProviders.profileName")}</span>
            <input name="displayNameField" defaultValue={existing?.displayNameField ?? "name"} required />
          </label>
          <label><span>{t("identityProviders.allowedAttributes")}</span>
            <input name="allowedAttributes" defaultValue={existing?.allowedAttributes.join(", ")}
              placeholder={protocol === "cas" ? "department, roles" : "org.type, roles"} autoCapitalize="none" spellCheck={false} />
          </label>
          {(protocol === "oidc" || protocol === "oauth2") && <Fragment key={protocol}>
            <label><span>{t("identityProviders.scope")}</span>
              <input name="scope" defaultValue={tokens?.scope ?? (protocol === "oidc" ? "openid profile" : "")} />
            </label>
            <label><span>{t("identityProviders.authMethod")}</span>
              <select name="tokenEndpointAuthMethod" defaultValue={tokens?.tokenEndpointAuthMethod ?? "client_secret_basic"}>
                <option value="client_secret_basic">client_secret_basic</option>
                <option value="client_secret_post">client_secret_post</option>
              </select>
            </label>
          </Fragment>}
          <label><span>{t("identityProviders.lifetime")}</span>
            <input name="lifetime" type="number" min="1" max="2147483647" defaultValue={existing?.sessionLifetimeSeconds ?? ""} />
          </label>
        </details>
      </>}
      {!stale && target && (target.protocol === "oidc" || target.protocol === "saml") &&
        <ProviderDirectory provider={target} callbackBaseUrl={catalog.callbackBaseUrl}
          busy={busy} setBusy={setBusy} redirect={redirect} onProviderChanged={markStale} />}
      {problem && <p role="alert" className="error">{t("identityProviders." + problem)}</p>}
      {!stale && status && <p role="status">{t("identityProviders." + status)}</p>}
      <div className="providerActions">
        <button type="button" className="secondary settingsEditButton" onClick={close}>{t("agentRunRow.cancel")}</button>
        {!deployment && <button type="button" onClick={event => {
          const form = event.currentTarget.form;
          if (form?.reportValidity()) void submit(form, "test-connection");
        }} className="secondary settingsEditButton"
          disabled={!available || !client}>{t("identityProviders.testConnection")}</button>}
        {target && <button type="button" disabled={dirty} onClick={event => {
          if (event.currentTarget.form) void submit(event.currentTarget.form, "test-login");
        }}
          className="secondary settingsEditButton">{t("identityProviders.testLogin")}</button>}
        {!deployment && <button type="submit" value="save" className="shPrimaryButton"
          disabled={!available || !client || !dirty}>{t("modelSettings.save")}</button>}
      </div>
    </fieldset>
  </form>;
}
