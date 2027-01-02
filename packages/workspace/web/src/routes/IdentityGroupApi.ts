import { ApiError, apiResponse, jsonOptions } from "../api";
import * as schema from "./IdentityGroups.generated";

export type RuleCatalog = schema.RuleEditor;
export type Rule = schema.RuleEntry;
export type RuleConfig = Omit<schema.RuleUpdate, "revision">;
export type RuleCondition = RuleConfig["condition"];
export type PreviewInput = schema.AttributePreview | schema.DirectoryPreview;
export type PreviewResult = schema.PreviewResult;

function base(workspaceId: string) {
  return `/api/workspaces/${encodeURIComponent(workspaceId)}/identity-groups`;
}

export function parseSample(text: string) {
  return schema.AttributePreview.shape.attributes.parse(JSON.parse(text));
}

export function conflictGroupId(error: unknown) {
  if (!(error instanceof ApiError) || error.status !== 409) return undefined;
  return schema.RuleConflict.safeParse(error.payload).data?.groupId ?? undefined;
}

async function request(path: string, options: RequestInit, status: number) {
  try {
    const response = await apiResponse(path, options);
    if (response.status !== status) throw new Error("identity_group_response_invalid");
    return response;
  } catch (error) {
    if (error instanceof ApiError && error.payload !== null) {
      const contract = error.status === 409 ? schema.RuleConflict : schema.ErrorResponse;
      if (!contract.safeParse(error.payload).success) throw new Error("identity_group_response_invalid");
    }
    throw error;
  }
}

export async function listIdentityRules(workspaceId: string, signal?: AbortSignal): Promise<RuleCatalog> {
  const response = await request(base(workspaceId), { signal }, 200);
  return schema.ListIdentityRules200Response.parse(await response.json());
}

export async function previewIdentityRule(workspaceId: string, input: PreviewInput, signal?: AbortSignal) {
  const body = schema.PreviewIdentityRuleBody.parse(input);
  const response = await request(`${base(workspaceId)}/preview`, { ...jsonOptions("POST", body), signal }, 200);
  return schema.PreviewIdentityRule200Response.parse(await response.json());
}

export async function saveIdentityRule(workspaceId: string, revision: string, input: RuleConfig, id?: string) {
  const path = `${base(workspaceId)}/rules`;
  if (id !== undefined) {
    const body = schema.UpdateIdentityRuleBody.parse({ ...input, revision });
    const response = await request(`${path}/${encodeURIComponent(id)}`, jsonOptions("PUT", body), 200);
    return schema.UpdateIdentityRule200Response.parse(await response.json());
  }
  const body = schema.CreateIdentityRuleBody.parse({ ...input, revision });
  const response = await request(path, jsonOptions("POST", body), 201);
  return schema.CreateIdentityRule201Response.parse(await response.json());
}

export async function changeIdentityRule(
  workspaceId: string, revision: string, id: string, action: "activate" | "deactivate" | "delete",
) {
  const path = `${base(workspaceId)}/rules/${encodeURIComponent(id)}`;
  if (action === "delete") {
    const query = new URLSearchParams(schema.DeleteIdentityRuleQueryParams.parse({ revision }));
    await request(`${path}?${query}`, { method: "DELETE" }, 204);
    return;
  }
  const body = action === "activate" ? schema.ActivateIdentityRuleBody : schema.DeactivateIdentityRuleBody;
  await request(`${path}/${action}`, jsonOptions("POST", body.parse({ revision })), 204);
}
