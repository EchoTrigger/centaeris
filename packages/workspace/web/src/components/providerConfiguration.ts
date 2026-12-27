import { apiJson } from "../api";

export const endpoint = "/api/admin/identity-providers";

export const protocols = { oidc: "OIDC", saml: "SAML 2.0", oauth2: "OAuth 2.0", cas: "CAS" };
export type Protocol = keyof typeof protocols;

export function isProtocol(value: unknown): value is Protocol {
  return typeof value === "string" && Object.hasOwn(protocols, value);
}

// OAuth clients already have a distinct wire shape without a protocol field.
type OAuth = { protocol?: undefined; clientId: string; authorizeUrl: string; tokenUrl: string; userinfoUrl: string };
type Oidc = { protocol: "oidc"; issuer: string; clientId: string };
type Saml = { protocol: "saml"; idpEntityId: string; ssoUrl: string; sloUrl: string | null };
type Cas = { protocol: "cas"; serverUrl: string };
type Binding = (OAuth | Oidc | Saml | Cas) & { logoutUrl: string | null };
type Client = Binding & { name: string };

type TokenOptions = {
  scope: string;
  tokenEndpointAuthMethod: "client_secret_basic" | "client_secret_post";
};

export type Configuration = (
  | (OAuth & TokenOptions & { subjectField: string })
  | (Oidc & TokenOptions)
  | Saml
  | (Cas & { casVersion: "2.0" | "3.0" })
) & {
  logoutUrl: string | null;
  clientSecretRef: string;
  displayName: string;
  displayNameField: string;
  allowedAttributes: string[];
  sessionLifetimeSeconds: number | null;
  workspaceIds: string[];
  showLoginButton: boolean;
  provisioningMode: "linkOnly" | "automatic" | "approval";
  targetWorkspaceId: string | null;
};

type Workspace = { id: string; name: string };
type Entry = {
  id: string;
  revision: string;
  owner: "database" | "deployment";
  configuration: Configuration | null;
};
export type Catalog = {
  providers: Entry[];
  secretRefs: Client[];
  workspaces: Workspace[];
  callbackBaseUrl: string;
};

export function exact(obj: unknown, fields: string[]) {
  return !!obj && typeof obj === "object" && Object.keys(obj).length === fields.length &&
    fields.every(key => Object.hasOwn(obj, key));
}

function nonempty(value: unknown) {
  return typeof value === "string" && !!value.trim();
}

function validBinding(value: Binding, fields: string[]) {
  if (!value || (value.logoutUrl !== null && !nonempty(value.logoutUrl))) return false;
  const common = [...fields, "logoutUrl"];
  switch (value.protocol) {
    case undefined:
      return exact(value, [...common, "clientId", "authorizeUrl", "tokenUrl", "userinfoUrl"])
        && [value.clientId, value.authorizeUrl, value.tokenUrl, value.userinfoUrl].every(nonempty);
    case "oidc":
      return exact(value, [...common, "protocol", "issuer", "clientId"])
        && nonempty(value.issuer) && nonempty(value.clientId);
    case "saml":
      return exact(value, [...common, "protocol", "idpEntityId", "ssoUrl", "sloUrl"])
        && nonempty(value.idpEntityId) && nonempty(value.ssoUrl) && (value.sloUrl === null || nonempty(value.sloUrl));
    case "cas":
      return exact(value, [...common, "protocol", "serverUrl"]) && nonempty(value.serverUrl);
    default:
      return false;
  }
}

export function validAttributes(fields: unknown): fields is string[] {
  return Array.isArray(fields) && fields.length <= 32
    && new Set(fields).size === fields.length
    && fields.every(v => typeof v === "string" && v.length <= 128
      && /^[A-Za-z_][A-Za-z0-9_-]*(\.[A-Za-z_][A-Za-z0-9_-]*){0,7}$/.test(v));
}

function validConfiguration(value: Configuration | null) {
  if (!value) return false;
  const fields = ["clientSecretRef", "displayName", "displayNameField", "allowedAttributes",
    "sessionLifetimeSeconds", "workspaceIds", "showLoginButton", "provisioningMode", "targetWorkspaceId"];
  if (value.protocol === "cas") {
    if (value.casVersion !== "2.0" && value.casVersion !== "3.0") return false;
    fields.push("casVersion");
  }
  if (value.protocol === undefined) {
    if (!nonempty(value.subjectField)) return false;
    fields.push("subjectField");
  }
  if (value.protocol === undefined || value.protocol === "oidc") {
    if (typeof value.scope !== "string" || (value.tokenEndpointAuthMethod !== "client_secret_basic"
      && value.tokenEndpointAuthMethod !== "client_secret_post")) return false;
    fields.push("scope", "tokenEndpointAuthMethod");
  }
  return validBinding(value, fields)
    && validAttributes(value.allowedAttributes)
    && [value.displayName, value.displayNameField, value.clientSecretRef].every(nonempty)
    && (value.sessionLifetimeSeconds === null || (Number.isInteger(value.sessionLifetimeSeconds) && value.sessionLifetimeSeconds > 0))
    && Array.isArray(value.workspaceIds) && value.workspaceIds.every(id => typeof id === "string" && id.length > 0)
    && typeof value.showLoginButton === "boolean"
    && (value.provisioningMode === "linkOnly" ? value.targetWorkspaceId === null
      : (value.provisioningMode === "automatic" || value.provisioningMode === "approval")
        && typeof value.targetWorkspaceId === "string" && value.workspaceIds.includes(value.targetWorkspaceId));
}

export async function loadConfiguration(signal: AbortSignal) {
  const data = await apiJson<Catalog>(endpoint + "/manage/configuration", { signal, cache: "no-store" });
  if (!exact(data, ["providers", "workspaces", "secretRefs", "callbackBaseUrl"]) ||
      typeof data.callbackBaseUrl !== "string" || !URL.canParse(data.callbackBaseUrl)
      || !Array.isArray(data.workspaces) || !data.workspaces.every(w => exact(w, ["id", "name"])
        && typeof w.id === "string" && typeof w.name === "string")
      || !Array.isArray(data.secretRefs) || !data.secretRefs.every(item => validBinding(item, ["name"]) && nonempty(item.name))
      || new Set(data.secretRefs.map(item => item.name)).size !== data.secretRefs.length
      || !Array.isArray(data.providers) || !data.providers.every(item =>
        exact(item, ["id", "owner", "revision", "configuration"]) && typeof item.id === "string"
        && typeof item.revision === "string" && /^[a-f0-9]{64}$/.test(item.revision)
        && (item.owner === "deployment" ? item.configuration === null :
          item.owner === "database" && validConfiguration(item.configuration)))) {
    throw new Error("provider_configuration_invalid");
  }
  return data;
}
