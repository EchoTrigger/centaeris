import { apiJson } from "../api";

export const endpoint = "/api/admin/identity-providers";

type Client = {
  name: string;
  clientId: string;
  authorizeUrl: string;
  tokenUrl: string;
  userinfoUrl: string;
  logoutUrl: string | null;
};

export type Configuration = Omit<Client, "name"> & {
  clientSecretRef: string;
  displayName: string;
  subjectField: string;
  displayNameField: string;
  allowedAttributes: string[];
  scope: string;
  tokenEndpointAuthMethod: "client_secret_basic" | "client_secret_post";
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

function exact(obj: unknown, fields: string[]) {
  return !!obj && typeof obj === "object" && Object.keys(obj).length === fields.length &&
    fields.every(key => Object.hasOwn(obj, key));
}

const endpoints = ["clientId", "authorizeUrl", "tokenUrl", "userinfoUrl", "logoutUrl"];
function validClient(item: Omit<Client, "name">) {
  return [item.clientId, item.authorizeUrl, item.tokenUrl, item.userinfoUrl].every(v => typeof v === "string" && v)
    && (item.logoutUrl === null || typeof item.logoutUrl === "string");
}

export function validAttributes(fields: unknown): fields is string[] {
  return Array.isArray(fields) && fields.length <= 32
    && new Set(fields).size === fields.length
    && fields.every(v => typeof v === "string" && v.length <= 128
      && /^[A-Za-z_][A-Za-z0-9_-]*(\.[A-Za-z_][A-Za-z0-9_-]*){0,7}$/.test(v));
}

function validConfiguration(value: Configuration | null) {
  return value !== null && exact(value, [...endpoints, "clientSecretRef", "displayName", "subjectField",
    "displayNameField", "allowedAttributes", "scope", "tokenEndpointAuthMethod", "sessionLifetimeSeconds", "workspaceIds", "showLoginButton",
    "provisioningMode", "targetWorkspaceId"])
    && validClient(value)
    && validAttributes(value.allowedAttributes)
    && [value.displayName, value.subjectField, value.displayNameField, value.scope, value.clientSecretRef]
      .every(v => typeof v === "string")
    && (value.tokenEndpointAuthMethod === "client_secret_basic" || value.tokenEndpointAuthMethod === "client_secret_post")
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
      || !Array.isArray(data.secretRefs) || !data.secretRefs.every(item => exact(item, ["name", ...endpoints])
        && typeof item.name === "string" && !!item.name && validClient(item))
      || !Array.isArray(data.providers) || !data.providers.every(item =>
        exact(item, ["id", "owner", "revision", "configuration"]) && typeof item.id === "string"
        && typeof item.revision === "string" && /^[a-f0-9]{64}$/.test(item.revision)
        && (item.owner === "deployment" ? item.configuration === null :
          item.owner === "database" && validConfiguration(item.configuration)))) {
    throw new Error("provider_configuration_invalid");
  }
  return data;
}
