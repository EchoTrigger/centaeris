import { useEffect, useMemo, useRef, useState } from "react";
import { z } from "zod";
import { ApiError, apiJson, jsonOptions } from "../api";
import { t } from "../i18n";
import { type Action, type Preview, previewSchema, receiptSchema } from "./IdentityGroupRules";

export type Context = { workspaceId: string; onLostAccess: () => void; onChanged?: () => void };
export function base(workspaceId: string) {
  return "/api/workspaces/" + encodeURIComponent(workspaceId) + "/identity-groups";
}

const failure = z.strictObject({ error: z.string(), field: z.string().optional() });
export type Failure = { message: string; field?: string; stale?: boolean };

function safeError(error: unknown, fallback: string, lostAccess: () => void): Failure {
  if (!(error instanceof ApiError)) return { message: t("identityGroups." + fallback) };
  if (error.message === "workspace_not_found" || error.status === 401) {
    lostAccess();
    return { message: t("settingsRoute.youDoNotHaveAccessToWorkspaceSettings") };
  }
  const body = failure.safeParse(error.payload).data;
  const field = body?.field;
  if (error.status === 403) return { message: t("identityGroups.rejected") };
  if (error.status === 503) return { message: t("identityGroups.engineFailed") };
  if (error.status === 409 || error.status === 404) {
    const conflict = error.message === "identity_groups_conflict";
    return { message: t(conflict ? "identityGroups.conflict" : "identityGroups.changed"), field, stale: true };
  }
  if (error.message === "identity_group_expression_invalid") {
    return { message: t("identityGroups.invalidExpression"), field: "rule.condition.expression" };
  }
  return { message: t(error.status === 400 ? "identityGroups.invalid" : "identityGroups." + fallback), field };
}

type Result<T> = { data?: T; error?: Failure };

// Keep the result bound to the exact input. Invalidating at render time also covers the
// interval between an edit and the next effect, before the previous request is aborted.
export function useRequest<T>(
  url: string | null, schema: z.ZodType<T>, onLostAccess: () => void,
  body?: object, delay = 0,
) {
  const payload = JSON.stringify(body);
  const [attempt, setAttempt] = useState(0);
  // A → B → A must wait for a new A, especially for a destructive confirmation.
  const request = useMemo(() => ({ url, payload, attempt }), [url, payload, attempt]);
  const [result, setResult] = useState<Result<T> & { request: typeof request }>();
  useEffect(() => {
    const { url, payload } = request;
    if (!url) return;
    const controller = new AbortController();
    const { signal } = controller;
    const send = async () => {
      try {
        const options = payload ? { method: "POST", body: payload } : {};
        const response = await apiJson<unknown>(url, { ...options, signal });
        if (!signal.aborted) setResult({ request, data: schema.parse(response) });
      } catch (error) {
        if (!signal.aborted) setResult({
          request, error: safeError(error, payload ? "previewFailed" : "loadFailed", onLostAccess),
        });
      }
    };
    const handle = delay ? window.setTimeout(send, delay) : undefined;
    if (!delay) void send();
    return () => {
      window.clearTimeout(handle);
      controller.abort();
    };
  }, [request, schema, onLostAccess, delay]);
  const current = result?.request === request ? result : undefined;
  return {
    data: current?.data, error: current?.error, loading: Boolean(url) && !current,
    reload: () => setAttempt(previous => previous + 1),
  };
}

const checks = previewSchema.refine(p => !p.test && !p.impact && !p.confirmation);
const tests = previewSchema.refine(p => !p.impact && !p.confirmation && (!!p.test !== !!p.conflicts.length));

function actionSchema(intent: string, groupId?: string, removeAssignments?: boolean) {
  return previewSchema.refine(({ test, conflicts, impact, confirmation }) => {
    if (test) return false;
    if (conflicts.length) return !impact && !confirmation;
    if (!impact || !confirmation) return false;
    const { distribution, groups, pending } = impact;
    if (intent === "changeExclusiveSet") {
      return !distribution && groups.some(row => row.relation === "direct" && row.groupId === groupId);
    }
    if (!distribution) return false;
    if (intent === "activate") return groups.length > 0;
    if (pending !== 0 || distribution.added) return false;
    if (intent === "revoke" || (intent === "delete" && removeAssignments)) return !distribution.retained;
    return !distribution.removed && !impact.effectiveMembersChanged && !impact.conflicts;
  });
}

export function usePreview<T extends { intent: string; groupId?: string; removeAssignments?: boolean }>(
  context: Context, body: T | null, delay = 0,
) {
  const { intent, groupId, removeAssignments } = body ?? {};
  const schema = useMemo(() => {
    if (!intent || intent === "save") return checks;
    if (intent === "test") return tests;
    return actionSchema(intent, groupId, removeAssignments);
  }, [intent, groupId, removeAssignments]);
  return useRequest(body ? base(context.workspaceId) + "/preview" : null, schema, context.onLostAccess, body ?? undefined, delay);
}

export function useWrite(context: Context) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<Failure>();
  const pending = useRef(false);
  const last = useRef<{ key: string; requestId: string } | null>(null);

  async function submit(path: string, method: "POST" | "PUT", body: object, ruleId?: string | null,
    expected?: { intent: Action["intent"]; impact: NonNullable<Preview["impact"]> },
  ) {
    if (pending.current) return;
    pending.current = true;
    setBusy(true);
    setError(undefined);
    try {
      const url = base(context.workspaceId) + path;
      const key = JSON.stringify([url, method, body]);
      // A lost response can be retried with the original idempotency key.
      if (last.current?.key !== key) last.current = { key, requestId: crypto.randomUUID() };
      const response = await apiJson<unknown>(url, jsonOptions(method, { ...body, requestId: last.current.requestId }));
      const receipt = receiptSchema.parse(response);
      if (ruleId === undefined ? !receipt.ruleId : receipt.ruleId !== ruleId) throw new Error("identity_rule_receipt_invalid");
      if ("kind" in receipt) {
        const action = expected?.intent ?? (ruleId === undefined ? "create" : "update");
        if (receipt.requestId !== last.current.requestId || receipt.action !== action) throw new Error("identity_rule_receipt_invalid");
      } else if (JSON.stringify(receipt.impact) !== JSON.stringify(expected?.impact ?? null)) {
        throw new Error("identity_rule_impact_changed");
      }
      return receipt;
    } catch (error) {
      setError(safeError(error, "saveFailed", context.onLostAccess));
    } finally {
      pending.current = false;
      setBusy(false);
    }
  }
  return { submit, busy, error, clearError: () => setError(undefined) };
}
