import { useEffect, useRef, useState, type FormEvent } from "react";
import { ApiError, apiJson, jsonOptions } from "../api";
import { useTranslation } from "../i18n";
import { authorizationUrl } from "./externalSignIn";
import { type Catalog, type Configuration, endpoint, loadConfiguration } from "./providerConfiguration";

type Target = { id: string; revision: string } | null;
type EditorProps = {
  target: Target;
  cancel: () => void;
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
  const { redirect, target, cancel } = props;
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
  if (failure || (catalog && target && entry?.revision !== target.revision)) {
    return <div className="settingsEditRow">
      <p className="error" role="alert">{t(failure ? "identityProviders.loadFailed" : "identityProviders.changed")}</p>
      <button type="button" className="secondary settingsEditButton" onClick={cancel}>{t("agentRunRow.cancel")}</button>
    </div>;
  }
  if (!catalog) return <p role="status">{t("agentChat.loading")}</p>;
  return <ProviderForm {...props} catalog={catalog} existing={entry?.configuration} />;
}

function ProviderForm({ catalog, existing, target, cancel, redirect, saved }: EditorProps & {
  catalog: Catalog;
  existing?: Configuration | null;
}) {
  const { t } = useTranslation();
  const [id, setId] = useState(target?.id ?? "");
  const [reference, setReference] = useState(existing?.clientSecretRef ?? "");
  const [status, setStatus] = useState<string>();
  const [error, setError] = useState<string>();
  const [busy, setBusy] = useState(false);
  const [dirty, setDirty] = useState(false);
  const pending = useRef<AbortController | null>(null);
  useEffect(() => () => pending.current?.abort(), []);
  const deployment = existing === null;
  const client = catalog.secretRefs.find(c => c.name === reference);
  const validId = /^[a-z][a-z0-9_-]{0,63}$/.test(id);
  const available = !deployment && catalog.secretRefs.length > 0 && catalog.workspaces.length > 0;

  async function submit(element: HTMLFormElement, action: "save" | "test-login" | "test-connection") {
    if (pending.current) return;
    const body: Record<string, unknown> = { id, revision: target?.revision ?? null };
    if (action === "test-login") {
      if (!target || dirty) return;
    } else {
      if (!client || !available || !validId) return;
      const form = new FormData(element);
      const field = (key: string) => String(form.get(key) ?? "").trim();
      const workspaceIds = form.getAll("workspaceIds").map(String);
      if (!workspaceIds.length) {
        setError("workspaceInvalid");
        return;
      }
      const { name, ...binding } = client;
      body.configuration = {
        ...binding, clientSecretRef: name, displayName: field("displayName"), workspaceIds,
        subjectField: field("subjectField"), displayNameField: field("displayNameField"),
        scope: field("scope"), showLoginButton: form.has("showLoginButton"),
        tokenEndpointAuthMethod: field("tokenEndpointAuthMethod") === "client_secret_post"
          ? "client_secret_post" : "client_secret_basic",
        sessionLifetimeSeconds: field("lifetime") ? Number(field("lifetime")) : null,
      } satisfies Configuration;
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
      else setError(message(reason));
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
      </>}
      {!deployment && <>
        <label><span>{t("identityProviders.client")}</span>
          <select value={reference} onChange={e => setReference(e.target.value)} required>
            <option value="" disabled>{t("identityProviders.chooseClient")}</option>
            {reference && !client && <option disabled value={reference}>{reference}</option>}
            {catalog.secretRefs.map(c => <option key={c.name} value={c.name}>{c.name}</option>)}
          </select>
        </label>
        {(!catalog.secretRefs.length || (reference && !client)) &&
          <p className="settingsEditNotice">{t(!catalog.secretRefs.length ? "identityProviders.noClients" : "identityProviders.unavailableClient")}</p>}
        <label><span>{t("identityProviders.subject")}</span>
          <input name="subjectField" defaultValue={existing?.subjectField} required />
        </label>
        <fieldset className="providerWorkspaces">
          <legend>{t("identityProviders.workspaces")}</legend>
          {catalog.workspaces.map(w => <label key={w.id}>
            <input type="checkbox" name="workspaceIds" value={w.id} defaultChecked={existing?.workspaceIds.includes(w.id)} />
            {w.name}
          </label>)}
          {!catalog.workspaces.length && <p className="settingsEditNotice">{t("identityProviders.noWorkspaces")}</p>}
        </fieldset>
        <label className="providerShow"><input type="checkbox" name="showLoginButton" defaultChecked={existing?.showLoginButton ?? true} />
          {t("identityProviders.show")}
        </label>
        <details>
          <summary>{t("identityProviders.advanced")}</summary>
          <label><span>{t("identityProviders.profileName")}</span>
            <input name="displayNameField" defaultValue={existing?.displayNameField ?? "name"} required />
          </label>
          <label><span>{t("identityProviders.scope")}</span>
            <input name="scope" defaultValue={existing?.scope} />
          </label>
          <label><span>{t("identityProviders.authMethod")}</span>
            <select name="tokenEndpointAuthMethod" defaultValue={existing?.tokenEndpointAuthMethod ?? "client_secret_basic"}>
              <option value="client_secret_basic">client_secret_basic</option>
              <option value="client_secret_post">client_secret_post</option>
            </select>
          </label>
          <label><span>{t("identityProviders.lifetime")}</span>
            <input name="lifetime" type="number" min="1" max="2147483647" defaultValue={existing?.sessionLifetimeSeconds ?? ""} />
          </label>
        </details>
      </>}
      {error && <p role="alert" className="error">{t("identityProviders." + error)}</p>}
      {status && <p role="status">{t("identityProviders." + status)}</p>}
      <div className="providerActions">
        <button type="button" className="secondary settingsEditButton" onClick={cancel}>{t("agentRunRow.cancel")}</button>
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
