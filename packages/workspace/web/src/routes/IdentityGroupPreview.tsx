import { ChevronRight } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { ApiError } from "../api";
import { useTranslation } from "../i18n";
import { parseSample, previewIdentityRule, type PreviewInput, type RuleCondition } from "./IdentityGroupApi";
import type { Choice } from "./IdentityGroupChoices";
import { RuleSelect } from "./IdentityGroupConditions";

export function RulePreview({ workspaceId, providerId, condition, directory, members, onLostAccess }: {
  workspaceId: string; providerId: string; condition: RuleCondition | null; directory: boolean;
  members: Choice[]; onLostAccess: () => void;
}) {
  const { t } = useTranslation();
  const [sample, setSample] = useState("");
  const [result, setResult] = useState<{ text: string; failed?: boolean }>();
  const [pending, setPending] = useState(false);
  const request = useRef<{ condition: RuleCondition | null; sample: string; controller: AbortController } | null>(null);
  const file = useRef<HTMLInputElement>(null);

  useEffect(() => {
    setPending(false);
    setResult(undefined);
    const context = { condition, sample, controller: new AbortController() };
    request.current = context;
    return () => context.controller.abort();
  }, [condition, sample]);

  async function load(input: HTMLInputElement) {
    const next = input.files?.[0];
    if (!next) return;
    input.value = "";
    const controller = request.current?.controller;
    if (!controller || pending) return;
    setResult(undefined);
    setPending(true);
    try {
      const text = await next.text();
      if (!controller.signal.aborted) setSample(text);
    } catch {
      if (!controller.signal.aborted) setResult({ text: t("identityGroups.invalidJson"), failed: true });
    } finally {
      if (!controller.signal.aborted) setPending(false);
    }
  }

  async function preview() {
    if (!condition || pending || request.current?.condition !== condition || request.current.sample !== sample) return;
    let input: PreviewInput;
    try {
      input = condition.kind === "directory" ? { providerId, condition, userId: sample }
        : { providerId, condition, attributes: parseSample(sample) };
    } catch {
      setResult({ text: t("identityGroups.invalidJson"), failed: true });
      return;
    }
    const controller = request.current?.controller;
    if (!controller) return;
    setPending(true);
    setResult(undefined);
    try {
      const response = await previewIdentityRule(workspaceId, input, controller.signal);
      if (!controller.signal.aborted) setResult({ text: t(`identityGroups.${response.result}`) });
    } catch (error) {
      if (controller.signal.aborted) return;
      if (error instanceof ApiError && error.message === "workspace_not_found") return onLostAccess();
      const key = error instanceof ApiError && error.message === "identity_group_expression_invalid"
        ? "expressionInvalid" : error instanceof ApiError && error.status === 503 ? "unavailableEvaluator" : "previewFailed";
      setResult({ text: t(`identityGroups.${key}`), failed: true });
    } finally {
      if (!controller.signal.aborted) setPending(false);
    }
  }

  return <details className="identityRulePreview">
    <summary aria-label={t("identityGroups.testCondition")}><ChevronRight aria-hidden="true" />{t("identityGroups.test")}</summary>
    {directory ? <RuleSelect value={sample} aria-label={t("identityGroups.testUser")} onChange={e => setSample(e.target.value)}>
      <option value="">{t("identityGroups.testUser")}</option>
      {members.map(m => <option key={m.id} value={m.id}>{m.name}</option>)}
    </RuleSelect> : <>
      <textarea value={sample} aria-label={t("identityGroups.json")} placeholder="JSON" rows={4}
        spellCheck={false} onChange={e => setSample(e.target.value)} />
      <input ref={file} type="file" accept=".json,application/json" hidden onChange={e => void load(e.target)} />
    </>}
    <div className="identityRuleTools">
      {!directory && <button type="button" disabled={pending} onClick={() => file.current?.click()}>{t("identityGroups.loadJson")}</button>}
      <button type="button" disabled={!condition || !sample.trim() || pending}
        onClick={() => void preview()}>{t(pending ? "identityGroups.checking" : "identityGroups.test")}</button>
      {result && <span role={result.failed ? "alert" : "status"}>{result.text}</span>}
    </div>
  </details>;
}
