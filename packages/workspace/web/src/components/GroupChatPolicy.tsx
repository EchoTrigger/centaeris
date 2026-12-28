import { useEffect, useRef, useState } from "react";
import { ApiError, apiJson, jsonOptions } from "../api";
import { memberLabel } from "../memberLabel";
import { useTranslation } from "../i18n";

type Group = { id: string; name: string; kind: string };
type Member = { membershipId: string; userId: string; displayName: string; email: string };
type Policy = {
  revision: number;
  priority: number;
  modelConfigRef: string | null;
  thinkingMode: string | null;
  allowModelSwitch: boolean | null;
  allowSourceSwitch: boolean | null;
  sourceIds: string[] | null;
};
type Issue = { code: string; groupIds: string[] };
type Settings = {
  policy: Policy;
  inheritedModelConfigRef: string | null;
  effective: Omit<Policy, "revision" | "priority">;
  models: { id: string; displayName: string; thinkingModes: string[] }[];
  sources: { id: string; name: string }[];
  issues: Issue[];
};

type Props = {
  workspaceId: string;
  group: Group;
  groups: Group[];
  members: Member[];
  draft?: Policy;
  onDraft: (value?: Policy) => void;
  onSaved: () => void;
  onLostAccess: () => void;
};

function sameSettings(a: Policy, b: Policy) {
  return a.priority === b.priority && a.modelConfigRef === b.modelConfigRef &&
    a.allowModelSwitch === b.allowModelSwitch && a.allowSourceSwitch === b.allowSourceSwitch &&
    a.thinkingMode === b.thinkingMode &&
    (a.sourceIds === b.sourceIds || (a.sourceIds?.length === b.sourceIds?.length &&
      a.sourceIds?.every(id => b.sourceIds?.includes(id))));
}

function checkResult(result: Settings) {
  if (!Number.isSafeInteger(result?.policy?.revision) || !result.effective ||
      (result.policy.allowSourceSwitch !== null && typeof result.policy.allowSourceSwitch !== "boolean") ||
      typeof result.effective.allowSourceSwitch !== "boolean" ||
      !Array.isArray(result.models) || !Array.isArray(result.sources) || !Array.isArray(result.issues)) {
    throw new Error("chat_policy_response_invalid");
  }
  return result;
}

function IssueList({ issues, groups }: { issues: Issue[]; groups: Group[] }) {
  const { t } = useTranslation();
  if (!issues.length) return null;
  const messages = new Set(issues.map(issue => {
    const names = groups.filter(group => issue.groupIds.includes(group.id)).map(group => group.name);
    const reason = t("chatPolicy." + issue.code, { defaultValue: t("chatPolicy.invalid") });
    return names.length ? t("chatPolicy.problem", { reason, groups: names.join(" / ") }) : reason;
  }));
  return <div className="chatPolicyError" role="alert">
    {Array.from(messages, message => <div key={message}>{message}</div>)}
  </div>;
}

function Preview({ data }: { data: Settings }) {
  const { t } = useTranslation();
  const { effective, models, sources } = data;
  const model = models.find(item => item.id === effective.modelConfigRef);
  const names = effective.sourceIds?.map(id => sources.find(item => item.id === id)?.name ?? t("chatPolicy.source_unavailable"));
  return <dl className="chatPolicyPreview">
    <dt>{t("developer.model")}</dt>
    <dd>{model?.displayName || (effective.modelConfigRef ? t("modelSettings.unavailableDefault") : t("chatPolicy.unset"))}</dd>
    {effective.thinkingMode && <><dt>{t("chatPolicy.effort")}</dt><dd>{effective.thinkingMode}</dd></>}
    <dt>{t("chatPolicy.switch")}</dt>
    <dd>{effective.allowModelSwitch ? t("chatPolicy.allow") : t("chatPolicy.lock")}</dd>
    <dt>{t("chatPolicy.sourceSwitch")}</dt>
    <dd>{effective.allowSourceSwitch ? t("chatPolicy.allow") : t("chatPolicy.lock")}</dd>
    <dt>{t("chatPolicy.sources")}</dt>
    <dd>{names?.length ? names.join(" / ") : t("chatPolicy.none")}</dd>
  </dl>;
}

export function GroupChatPolicy({ workspaceId, group, groups, members, draft, onDraft, onSaved, onLostAccess }: Props) {
  const { t } = useTranslation();
  const endpoint = "/api/workspaces/" + encodeURIComponent(workspaceId) + "/groups/" + encodeURIComponent(group.id) + "/chat-policy";
  const [settings, setSettings] = useState<Settings | null>(null);
  const [preview, setPreview] = useState<Settings | null>(null);
  const [error, setError] = useState("");
  const [issues, setIssues] = useState<Issue[]>([]);
  const [busy, setBusy] = useState(false);
  const [memberId, setMemberId] = useState("");
  const [reload, setReload] = useState(0);
  const pending = useRef<AbortController | null>(null);

  // biome-ignore lint/correctness/useExhaustiveDependencies(reload): Explicit reload after a revision conflict.
  useEffect(() => {
    const controller = new AbortController();
    setSettings(null);
    setError("");
    setPreview(null);
    setIssues([]);
    apiJson<Settings>(endpoint, { signal: controller.signal }).then(checkResult).then(data => {
      if (!controller.signal.aborted) setSettings(data);
    }).catch(reason => {
      if (controller.signal.aborted) return;
      if (reason instanceof ApiError && reason.message === "workspace_not_found") onLostAccess();
      else setError("loadFailed");
    });
    return () => {
      controller.abort();
      pending.current?.abort();
    };
  }, [endpoint, onLostAccess, reload]);

  function refresh() {
    onDraft();
    setReload(value => value + 1);
  }
  if (!settings) return error
    ? <p role="alert" className="chatPolicyError">{t("chatPolicy.loadFailed")} <button type="button" onClick={refresh}>{t("agentRunRow.reload")}</button></p>
    : <p role="status">{t("agentChat.loading")}</p>;

  const baseline = settings.policy;
  const value = draft ?? baseline;
  const changed = !sameSettings(value, baseline);
  const stale = error === "changed" || value.revision !== baseline.revision;
  const custom = group.kind === "custom";
  const modelRef = value.modelConfigRef ?? settings.inheritedModelConfigRef;
  const currentModel = settings.models.find(model => model.id === modelRef);
  const unavailable = value.sourceIds?.filter(id => !settings.sources.some(source => source.id === id)) ?? [];
  const sources = [...settings.sources, ...unavailable.map(id => ({ id, name: t("chatPolicy.source_unavailable") }))];
  const inherited = custom ? t("chatPolicy.inherit") : t("chatPolicy.unset");
  const shownIssues = issues.length ? issues : preview?.issues ?? (changed ? [] : settings.issues);

  function edit(change: Partial<Policy>) {
    const next = { ...value, ...change };
    onDraft(sameSettings(next, baseline) ? undefined : next);
    setError("");
    setIssues([]);
    setPreview(null);
  }

  function switchControl(key: "allowModelSwitch" | "allowSourceSwitch", label: string) {
    return <label className="modelSettingRow">
      <span>{label}</span>
      <select value={String(value[key] ?? (custom ? "" : true))} onChange={event => {
        const allow = event.target.value === "" ? null : event.target.value === "true";
        if (!custom && key === "allowSourceSwitch" && allow === false && value.sourceIds === null) {
          edit({ allowSourceSwitch: false, sourceIds: [] });
        } else {
          edit({ [key]: allow });
        }
      }}>
        {custom && <option value="">{inherited}</option>}
        <option value="true">{t("chatPolicy.allow")}</option>
        <option value="false">{t("chatPolicy.lock")}</option>
      </select>
    </label>;
  }

  async function submit(save: boolean, membershipId = memberId) {
    if (pending.current || stale) return;
    const controller = new AbortController();
    pending.current = controller;
    setBusy(true);
    setError("");
    setIssues([]);
    setPreview(null);
    try {
      const payload = !save && membershipId ? { ...value, membershipId } : value;
      const result = checkResult(await apiJson<Settings>(save ? endpoint : endpoint + "/preview", {
        ...jsonOptions(save ? "PUT" : "POST", payload), signal: controller.signal,
      }));
      if (controller.signal.aborted) return;
      if (!save) {
        setPreview(result);
      } else if (result.policy.revision <= value.revision || !sameSettings(value, result.policy)) {
        setError("changed");
      } else {
        setSettings(result);
        onDraft();
        onSaved();
      }
    } catch (reason) {
      if (controller.signal.aborted) return;
      if (!save && membershipId) setMemberId("");
      if (reason instanceof ApiError) {
        if (reason.message === "workspace_not_found") return onLostAccess();
        if (reason.message === "chat_policy_changed") return setError("changed");
        const problems = (reason.payload as { issues?: Issue[] } | null)?.issues;
        if (Array.isArray(problems) && problems.length) return setIssues(problems);
      }
      setError(save ? "saveFailed" : "previewFailed");
    } finally {
      pending.current = null;
      if (!controller.signal.aborted) setBusy(false);
    }
  }

  return <div className="groupChatPolicy" aria-busy={busy}>
    <form onSubmit={event => { event.preventDefault(); if (changed && !busy && !stale) void submit(true); }}>
      <fieldset className="settingsPanel settingsListPanel" disabled={busy || stale}>
        <label className="modelSettingRow">
          <span>{t("chatPolicy.model")}</span>
          <select value={value.modelConfigRef ?? ""} onChange={event =>
            edit({ modelConfigRef: event.target.value || null, thinkingMode: null })}>
            <option value="">{inherited}</option>
            {value.modelConfigRef && !currentModel &&
              <option value={value.modelConfigRef} disabled>{t("modelSettings.unavailableDefault")}</option>}
            {settings.models.map(item => <option value={item.id} key={item.id}>{item.displayName}</option>)}
          </select>
        </label>
        {Boolean(currentModel?.thinkingModes.length || value.thinkingMode) && <label className="modelSettingRow">
          <span>{t("chatPolicy.effort")}</span>
          <select value={value.thinkingMode ?? ""} onChange={event => edit({ thinkingMode: event.target.value || null })}>
            <option value="">{custom ? inherited : t("chatPolicy.modelDefault")}</option>
            {value.thinkingMode && !currentModel?.thinkingModes.includes(value.thinkingMode) &&
              <option value={value.thinkingMode} disabled>{value.thinkingMode}</option>}
            {currentModel?.thinkingModes.map(mode => <option key={mode} value={mode}>{mode}</option>)}
          </select>
        </label>}
        {switchControl("allowModelSwitch", t("chatPolicy.switch"))}
        {switchControl("allowSourceSwitch", t("chatPolicy.sourceSwitch"))}
        {custom && <label className="modelSettingRow">
          <span>{t("chatPolicy.priority")}</span>
          <input type="number" min={0} max={100} required value={value.priority}
            onChange={event => edit({ priority: Number(event.target.value) })} />
        </label>}
      </fieldset>
      <fieldset className="settingsPanel chatPolicySources" disabled={busy || stale}>
        <legend>{t("chatPolicy.sources")}</legend>
        {custom && <label>
          <input type="checkbox" checked={value.sourceIds === null}
            onChange={event => edit({ sourceIds: event.target.checked ? null : [] })} />
          {t("chatPolicy.inherit")}
        </label>}
        {(!custom || value.sourceIds !== null) && (sources.length ? <div>
          {sources.map(source => {
            const checked = Boolean(value.sourceIds?.includes(source.id));
            return <label key={source.id}>
              <input type="checkbox" checked={checked} disabled={!checked && (value.sourceIds?.length ?? 0) >= 16}
                onChange={event => edit({ sourceIds: event.target.checked
                  ? [...value.sourceIds ?? [], source.id]
                  : (value.sourceIds ?? []).filter(id => id !== source.id) })} />
              {source.name}
            </label>;
          })}
        </div> : <span>{t("chatPolicy.noSources")}</span>)}
        {value.sourceIds?.length === 16 && <small role="status">{t("chatPolicy.limit")}</small>}
      </fieldset>
      <IssueList issues={shownIssues} groups={groups} />
      {(error || stale) && <p className="chatPolicyError" role="alert">
        {t(stale ? "chatPolicy.changed" : "chatPolicy." + error)}
        {stale && <button type="button" onClick={refresh}>{t("agentRunRow.reload")}</button>}
      </p>}
      <footer>
        <button type="button" disabled={busy || stale} onClick={event => {
          if (event.currentTarget.form?.reportValidity()) void submit(false);
        }}>{t("chatPolicy.preview")}</button>
        <button type="submit" className="shPrimaryButton" disabled={!changed || busy || stale}>{t("modelSettings.save")}</button>
      </footer>
    </form>
    {preview && <section className="settingsPanel" aria-live="polite">
      <label className="modelSettingRow">
        <span>{t("chatPolicy.preview")}</span>
        <select value={memberId} onChange={event => {
          setMemberId(event.target.value);
          void submit(false, event.target.value);
        }}>
          <option value="">{group.name}</option>
          {members.map(member => <option key={member.membershipId} value={member.membershipId}>{memberLabel(member)}</option>)}
        </select>
      </label>
      {!preview.issues.length && <Preview data={preview} />}
    </section>}
  </div>;
}
