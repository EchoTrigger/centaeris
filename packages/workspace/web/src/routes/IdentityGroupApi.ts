import { useCallback, useEffect, useEffectEvent, useMemo, useRef, useState } from "react";
import type { z } from "zod";
import { ApiError, apiJson, apiResponse, jsonOptions } from "../api";
import { t } from "../i18n";
import { operations } from "./IdentityGroupContract";
import {
  type Action, type Item, type Member, type Preview, type PreviewInput, type Rule, type RuleOptions, memberSchema,
} from "./IdentityGroupRules";

export type Context = {
  workspaceId: string; onLostAccess: () => void; onChanged?: () => void;
  optionsCache?: React.RefObject<RuleOptions | undefined>;
};
export type Failure = { message: string; field?: string; stale?: boolean; missing?: boolean };
type Operation = keyof typeof operations;
type Output<K extends Operation> = z.output<typeof operations[K]["success"]>;
type ImpactPreview = Extract<Preview, { kind: "impact" }>;

function failure(error: unknown, fallback: string, lostAccess: () => void): Failure {
  if (!(error instanceof ApiError)) return { message: t("identityGroups." + fallback) };
  if (error.message === "workspace_not_found" || error.status === 401) {
    lostAccess();
    return { message: t("settingsRoute.youDoNotHaveAccessToWorkspaceSettings") };
  }
  if (error.status === 403) return { message: t("identityGroups.rejected") };
  if (error.status === 503) return { message: t("identityGroups.engineFailed") };
  if (error.status === 404) return { message: t("identityGroups.changed"), stale: true, missing: true };
  if (error.status === 409) {
    const conflict = error.payload === "invalidState";
    return { message: t(conflict ? "identityGroups.conflict" : "identityGroups.changed"), stale: true };
  }
  if (error.payload === "rule.condition.expression") {
    return { message: t("identityGroups.invalidExpression"), field: error.payload };
  }
  return { message: t(error.status === 400 ? "identityGroups.invalid" : "identityGroups." + fallback) };
}

type Call = [workspaceId: string, suffix?: string, params?: object, signal?: AbortSignal, method?: "POST" | "PUT", body?: object];

function request<K extends Operation>(name: K, ...args: Call): Promise<Output<K>>;
async function request(name: Operation, ...[workspaceId, suffix = "", params = {}, signal, method, body]: Call) {
  const op = operations[name];
  op.params.parse({ workspace_id: workspaceId, ...params });
  const url = "/api/workspaces/" + encodeURIComponent(workspaceId) + "/identity-groups" + suffix;
  const options = "body" in op ? jsonOptions(method ?? "POST", op.body.parse(body)) : {};
  let response: Response;
  try {
    response = await apiResponse(url, { ...options, signal });
  } catch (error) {
    if (!(error instanceof ApiError)) throw error;
    const accepted = op.errors[error.status]?.safeParse(error.payload).data;
    if (!accepted && error.status !== 401 && error.status !== 403) throw new Error("identity_rule_unexpected_error");
    const detail = accepted && ("field" in accepted ? accepted.field : "reason" in accepted ? accepted.reason : null);
    throw new ApiError(accepted?.error ?? "request_failed", error.status, detail);
  }
  if (response.status !== op.status) throw new Error("identity_rule_unexpected_status");
  return op.success.parse(await response.json());
}

export function useMissing(error: Failure | undefined, close: () => void) {
  const onMissing = useEffectEvent(close);
  useEffect(() => {
    if (error?.missing) onMissing();
  }, [error]);
}

function changed(): never {
  throw new ApiError("identity_groups_changed", 409);
}

// Invalidate synchronously on an input change. Returning from A to B to A must
// never restore the first confirmation or a result issued for a different user.
function useLoad<T>(
  context: Context, key: string | null, load: (signal: AbortSignal) => Promise<T>,
  { delay = 0, refreshOnFocus = false, fallback = "loadFailed" } = {},
) {
  const [attempt, setAttempt] = useState(0);
  const { workspaceId, onLostAccess } = context;
  const token = useMemo(() => ({ workspaceId, key, attempt }), [workspaceId, key, attempt]);
  const [result, setResult] = useState<{ token: typeof token; data?: T; error?: Failure }>();
  const reload = useCallback(() => setAttempt(previous => previous + 1), []);
  const send = useEffectEvent(async (current: typeof token, signal: AbortSignal) => {
    if (current !== token || signal.aborted) return;
    try {
      const data = await load(signal);
      if (!signal.aborted) setResult({ token: current, data });
    } catch (error) {
      if (!signal.aborted) setResult({ token: current, error: failure(error, fallback, onLostAccess) });
    }
  });
  useEffect(() => {
    if (token.key === null) return;
    const controller = new AbortController();
    const start = () => void send(token, controller.signal);
    const handle = delay ? window.setTimeout(start, delay) : undefined;
    if (!delay) start();
    return () => {
      window.clearTimeout(handle);
      controller.abort();
    };
  }, [token, delay]);
  useEffect(() => {
    if (!refreshOnFocus || key === null) return;
    window.addEventListener("focus", reload);
    return () => window.removeEventListener("focus", reload);
  }, [key, refreshOnFocus, reload]);
  const current = result?.token === token ? result : undefined;
  return { data: current?.data, error: current?.error, loading: key !== null && !current, reload };
}

export function useRuleIndex(context: Context, enabled: boolean, refreshOnFocus: boolean) {
  return useLoad(context, enabled ? "index" : null, signal =>
    request("identityRuleIndex", context.workspaceId, "", {}, signal), { refreshOnFocus });
}

export function useSearch(context: Context, revision: string, query: string) {
  return useLoad(context, query ? revision + query : null, async signal => {
    const result = await request("searchIdentityRules", context.workspaceId, "/rules/search", {}, signal, "POST", { revision, query });
    if (result.revision !== revision) changed();
    return new Set(result.ruleIds);
  }, { delay: 250 });
}

async function details(context: Context, ruleId: string, signal: AbortSignal) {
  const data = await request("identityRuleDetails", context.workspaceId, "/rules/" + encodeURIComponent(ruleId), { rule_id: ruleId }, signal);
  if (data.summary.ruleId !== ruleId) changed();
  return data;
}

export function useDetails(context: Context, ruleId?: string, refreshOnFocus = false) {
  return useLoad(context, ruleId ?? null, signal => details(context, ruleId!, signal), { refreshOnFocus });
}

// Options are page-scoped and revision-bound. Never cache live membership counts or actions.
async function readOptions(context: Context, revision: string, signal: AbortSignal) {
  const { workspaceId, optionsCache } = context;
  if (optionsCache?.current?.revision === revision) return optionsCache.current;
  const options = await request("identityRuleOptions", workspaceId, "/options", {}, signal);
  if (!signal.aborted && optionsCache && options.revision === revision) optionsCache.current = options;
  return options;
}

export function useEditorData(context: Context, enabled: boolean, ruleId?: string, createRevision?: string) {
  return useLoad(context, enabled ? ruleId ?? createRevision ?? "create" : null, async signal => {
    for (let attempt = 0; attempt < 2; attempt++) {
      const detail = ruleId ? await details(context, ruleId, signal) : undefined;
      if (detail && !detail.summary.availableActions.includes("edit")) return { detail, options: undefined };
      let revision = detail?.revision ?? createRevision;
      if (!revision || (!detail && attempt)) {
        const index = await request("identityRuleIndex", context.workspaceId, "", {}, signal);
        if (!index.availableActions.includes("create")) changed();
        revision = index.revision;
      }
      const options = await readOptions(context, revision, signal);
      if (revision === options.revision) return { detail, options };
      signal.throwIfAborted();
    }
    changed();
  });
}

export function useTestOptions(context: Context, revision: string, enabled: boolean) {
  return useLoad(context, enabled ? revision : null, async signal => {
    const options = await readOptions(context, revision, signal);
    if (options.revision !== revision) changed();
    return options;
  });
}

export function useGroupRules(context: Context, groupId: string, refreshOnFocus: boolean) {
  return useLoad(context, groupId, async signal => {
    const data = await request("identityGroupRules", context.workspaceId,
      "/groups/" + encodeURIComponent(groupId) + "/rules", { group_id: groupId }, signal);
    if (data.group.id !== groupId) changed();
    return data;
  }, { refreshOnFocus });
}

type SourceMember = Pick<Member, "membershipId" | "userId"> & { groupId: string };

export function useMemberRules(context: Context, member?: SourceMember, refreshOnFocus = true) {
  return useLoad(context, member ? JSON.stringify([member.groupId, member.membershipId, member.userId]) : null, async signal => {
    const { groupId, membershipId, userId } = member!;
    const data = await request("identityMemberRules", context.workspaceId,
      "/groups/" + encodeURIComponent(groupId) + "/members/" + encodeURIComponent(membershipId) + "/rules",
      { group_id: groupId, membership_id: membershipId }, signal);
    if (data.groupId !== groupId || data.membershipId !== membershipId || data.userId !== userId) changed();
    return data;
  }, { refreshOnFocus });
}

export function useMembers(context: Context, enabled: boolean) {
  return useLoad(context, enabled ? "members" : null, async signal => {
    const url = "/api/workspaces/" + encodeURIComponent(context.workspaceId) + "/members";
    return memberSchema.parse(await apiJson<unknown>(url, { signal })).members;
  });
}

function matchesSubject(subject: ImpactPreview["subject"], action: Action) {
  return subject.kind === "rule" ? "ruleId" in action && subject.ruleId === action.ruleId
    : "groupId" in action && subject.groupId === action.groupId;
}

function sameTargets(expected: string[], actual: string[]) {
  const ids = new Set(expected);
  return ids.size === actual.length && actual.every(id => ids.delete(id));
}

function matchesPreview(preview: Preview, input: PreviewInput, item?: Item) {
  if (preview.revision !== input.revision || preview.intent !== input.intent) return false;
  if (preview.kind === "conflict") return true;
  const published = item?.publishedTargets.map(group => group.id) ?? [];
  if (preview.kind === "validation") return input.intent === "save" && sameTargets(
    [...published, ...input.rule.targets.map(target => target.groupId)], preview.affectedGroupIds,
  );
  if (preview.kind === "test") return input.intent === "test" && preview.result.kind === input.observation.kind;
  if (input.intent === "test" || input.intent === "save" || !matchesSubject(preview.subject, input)) return false;
  const { distribution, groups, pending } = preview.impact;
  const direct = groups.filter(row => row.relation === "direct").map(row => row.groupId);
  const keep = input.intent === "deactivate" || (input.intent === "delete" && !input.removeAssignments);
  if (keep ? preview.retention?.count !== preview.impact.members : preview.retention !== null) return false;
  if (input.intent === "changeExclusiveSet") {
    return !distribution && sameTargets([input.groupId], direct);
  }
  if (!distribution) return false;
  if (input.intent === "activate") {
    return !!item && sameTargets([...published, ...item.candidateTargets.map(group => group.id)], direct);
  }
  // A deleted rule can be revoked from its group without an accessible detail.
  if (item && !sameTargets(published, direct)) return false;
  if (pending !== 0 || distribution.added) return false;
  if (input.intent === "revoke" || (input.intent === "delete" && input.removeAssignments)) return !distribution.retained;
  return !distribution.removed && !preview.impact.effectiveMembersChanged && !preview.impact.conflicts;
}

export function usePreview(context: Context, input: PreviewInput | null, delay = 0, item?: Item) {
  return useLoad(context, input && JSON.stringify(input), async signal => {
    const result = await request("identityRulePreview", context.workspaceId, "/preview", {}, signal, "POST", input!);
    if (!input || !matchesPreview(result, input, item)) throw new Error("identity_rule_preview_mismatch");
    return result;
  }, { delay, fallback: "previewFailed" });
}

const commands = {
  activate: "activateIdentityRule", deactivate: "deactivateIdentityRule", delete: "deleteIdentityRule", revoke: "revokeIdentityRule",
} as const;

type Change = { rule: Rule; revision: string; ruleId?: string } |
  { action: Action; preview: ImpactPreview; removeAssignments: boolean };

async function write(workspaceId: string, change: Change, requestId: string) {
  if ("rule" in change) {
    const { rule, revision, ruleId } = change;
    const body = { revision, rule, requestId };
    const receipt = ruleId
      ? await request("updateIdentityRule", workspaceId, "/rules/" + ruleId, { rule_id: ruleId }, undefined, "PUT", body)
      : await request("createIdentityRule", workspaceId, "/rules", {}, undefined, "POST", body);
    if (receipt.requestId !== requestId || !receipt.ruleId || (ruleId && receipt.ruleId !== ruleId) ||
      (receipt.kind === "historical" ? receipt.action !== (ruleId ? "update" : "create") : receipt.kind !== "saved")) {
      throw new Error("identity_rule_receipt_invalid");
    }
    return receipt.ruleId;
  }

  const { action, preview, removeAssignments } = change;
  const { revision, confirmation, impact } = preview;
  const body = { revision, confirmation, requestId };
  const receipt = action.intent === "changeExclusiveSet"
    ? await request("changeIdentityExclusiveSet", workspaceId, "/groups/" + encodeURIComponent(action.groupId) + "/exclusive-set",
      { group_id: action.groupId }, undefined, "PUT", { ...body, exclusiveSet: action.exclusiveSet })
    : await request(commands[action.intent], workspaceId, "/rules/" + action.ruleId + "/" + action.intent,
      { rule_id: action.ruleId }, undefined, "POST", action.intent === "delete" ? { ...body, removeAssignments } : body);
  if (receipt.requestId !== requestId) throw new Error("identity_rule_receipt_invalid");
  if (receipt.kind === "historical") {
    if (receipt.action !== action.intent || receipt.ruleId !== ("ruleId" in action ? action.ruleId : null)) {
      throw new Error("identity_rule_receipt_invalid");
    }
  } else if (receipt.kind !== "applied" || receipt.intent !== action.intent || !matchesSubject(receipt.subject, action)
    || JSON.stringify(receipt.impact) !== JSON.stringify(impact)) throw new Error("identity_rule_impact_changed");
  return true;
}

export function useWrite(context: Context) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<Failure>();
  const pending = useRef(false);
  const last = useRef<{ key: string; requestId: string } | null>(null);
  async function submit(change: Change) {
    if (pending.current) return;
    pending.current = true;
    setBusy(true);
    setError(undefined);
    try {
      const key = JSON.stringify([context.workspaceId, change]);
      if (last.current?.key !== key) last.current = { key, requestId: crypto.randomUUID() };
      return await write(context.workspaceId, change, last.current.requestId);
    } catch (error) {
      setError(failure(error, "saveFailed", context.onLostAccess));
    } finally {
      pending.current = false;
      setBusy(false);
    }
  }
  return { submit, busy, error, clearError: () => { setError(undefined); last.current = null; } };
}
