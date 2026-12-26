import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, apiJson, jsonOptions } from "../api";
import { useTranslation } from "../i18n";
import { WorkspaceDialog } from "./WorkspaceDialog";

function validGroups(groups) {
  return Array.isArray(groups) && groups.every(group => group && Object.keys(group).length === 2
    && typeof group.id === "string" && group.id && typeof group.name === "string")
    && new Set(groups.map(group => group.id)).size === groups.length;
}

function validAudience(audience, groups) {
  if (!audience || typeof audience.allMembers !== "boolean" || !Array.isArray(audience.groupIds)) return false;
  const { allMembers, groupIds } = audience;
  return Object.keys(audience).length === 2 && (!allMembers || !groupIds.length)
    && new Set(groupIds).size === groupIds.length && groupIds.every(id => groups.some(group => group.id === id));
}

function validAccess(access, groups) {
  return access && Object.keys(access).length === 3 && Number.isSafeInteger(access.revision) && access.revision > 0
    && validAudience(access.chat, groups) && validAudience(access.title, groups);
}

function permissionTargets({ groups, models }, rankingConfig) {
  if (!validGroups(groups) || !Array.isArray(models)
    || !models.every(model => typeof model?.id === "string" && model.id && validAccess(model.access, groups))
    || new Set(models.map(model => model.id)).size !== models.length) throw new Error("model_access_invalid");
  const { ranking, groups: rankingGroups } = rankingConfig;
  if (!validGroups(rankingGroups) || !Number.isSafeInteger(ranking.revision) || ranking.revision < 0
    || !validAudience(ranking.audience, rankingGroups)) throw new Error("model_access_invalid");
  const targets = models.map(model => ({
    id: model.id, path: "models/" + encodeURIComponent(model.id), groups, access: model.access,
    label: [model.displayName || model.modelName, model.providerDisplayName].filter(Boolean).join(" · "),
  }));
  targets.push({ path: "material-ranking", groups: rankingGroups,
    access: { revision: ranking.revision, audience: ranking.audience } });
  return targets;
}

function sameAudience(left, right) {
  return left.allMembers === right.allMembers && left.groupIds.length === right.groupIds.length
    && left.groupIds.every(id => right.groupIds.includes(id));
}

function sameAccess(left, right) {
  return left.audience ? sameAudience(left.audience, right.audience)
    : sameAudience(left.chat, right.chat) && sameAudience(left.title, right.title);
}

function savedAccess(result, target, draft) {
  const saved = target.id ? result.model?.access : result.ranking;
  if (saved?.revision !== draft.revision + 1) return false;
  if (target.id) {
    return result.model.id === target.id && validAccess(saved, target.groups) && sameAccess(draft, saved);
  }
  return validGroups(result.groups) && validAudience(saved.audience, result.groups) && sameAccess(draft, saved);
}

function ModelAudience({ label, groups, value, onChange, disabled }) {
  const { t } = useTranslation();
  const selected = new Set(value.groupIds);
  const allMembers = t("workspaceGroupsRoute.allMembers");
  return <fieldset className="modelAudience" disabled={disabled}>
    <legend>{label}</legend>
    <div>
      <label><input type="checkbox" checked={value.allMembers}
        onChange={event => onChange({ allMembers: event.target.checked, groupIds: [] })} />
        <span>{allMembers}</span>
      </label>
      {groups.map(group => <label key={group.id}>
        <input type="checkbox" checked={selected.has(group.id)} onChange={event => onChange({
          allMembers: false,
          groupIds: event.target.checked ? [...value.groupIds, group.id] : value.groupIds.filter(id => id !== group.id),
        })} />
        <span>{group.name.trim().toLowerCase() === allMembers.toLowerCase()
          ? t("workspaceGroupsRoute.namedGroup", { name: group.name }) : group.name}</span>
      </label>)}
    </div>
    {!value.allMembers && !selected.size && <small role="status">{t("workspaceGroupsRoute.noMembers")}</small>}
  </fieldset>;
}

function lostPermission(error) {
  return error instanceof ApiError && (error.message === "workspace_not_found" || error.status === 403);
}

export function ModelPermissionsDialog({ workspaceId, onLostAccess, onClose, onSaved }) {
  const { t } = useTranslation();
  const base = "/api/workspaces/" + encodeURIComponent(workspaceId);
  const [targets, setTargets] = useState(null);
  const [selected, setSelected] = useState("");
  const [draft, setDraft] = useState(null);
  const [error, setError] = useState("");
  const [saving, setSaving] = useState(false);
  const pending = useRef(null);
  const target = targets?.find(item => item.path === selected) ?? targets?.[0];
  const access = draft ?? target?.access;
  const changed = draft && !sameAccess(draft, target.access);
  const needsReload = error === "accessLoadFailed" || error === "accessChanged";

  const reload = useCallback(async () => {
    const controller = new AbortController();
    pending.current = controller;
    setTargets(null);
    setDraft(null);
    setError("");
    const options = { signal: controller.signal };
    try {
      const [models, ranking] = await Promise.all([
        apiJson(base + "/models", options), apiJson(base + "/material-ranking", options),
      ]);
      if (!controller.signal.aborted) setTargets(permissionTargets(models, ranking));
    } catch (reason) {
      if (controller.signal.aborted) return;
      if (lostPermission(reason)) void onLostAccess();
      else setError("accessLoadFailed");
    } finally {
      if (pending.current === controller) pending.current = null;
    }
  }, [base, onLostAccess]);

  useEffect(() => {
    void reload();
    return () => pending.current?.abort();
  }, [reload]);

  async function save(event) {
    event.preventDefault();
    if (!changed || needsReload || pending.current) return;
    const controller = new AbortController();
    pending.current = controller;
    setSaving(true);
    setError("");
    try {
      const payload = target.id ? { access: draft } : draft;
      const result = await apiJson(base + "/" + target.path, { ...jsonOptions("PATCH", payload), signal: controller.signal });
      if (controller.signal.aborted) return;
      if (!savedAccess(result, target, draft)) setError("accessChanged");
      else onSaved();
    } catch (reason) {
      if (controller.signal.aborted) return;
      if (lostPermission(reason)) void onLostAccess();
      else if (reason instanceof ApiError && [400, 404, 409].includes(reason.status)) setError("accessChanged");
      else setError("accessSaveFailed");
    } finally {
      if (pending.current === controller) pending.current = null;
      if (!controller.signal.aborted) setSaving(false);
    }
  }

  function audience(key, label) {
    return <ModelAudience groups={target.groups} label={label} value={access[key]} disabled={saving || needsReload}
      onChange={next => { setError(""); setDraft({ ...access, [key]: next }); }} />;
  }

  return <WorkspaceDialog className="settingsEditDialog modelPermissionsDialog"
    title={t("workspaceGroupsRoute.modelPermissions")} busy={saving} onClose={onClose}
    error={error ? t("workspaceGroupsRoute." + error) : ""}>
    {!target && !error && <p role="status">{t("agentChat.loading")}</p>}
    <form onSubmit={save}>
      {target && <>
        <label>{t("developer.model")}
          <select value={target.path} disabled={saving || needsReload || Boolean(changed)}
            onChange={event => { setSelected(event.target.value); setDraft(null); setError(""); }}>
            {targets.map(item => <option key={item.path} value={item.path}>{item.label || t("workspaceGroupsRoute.rankingAccess")}</option>)}
          </select>
        </label>
        {target.id ? <>
          {audience("chat", t("workspaceGroupsRoute.chatAccess"))}
          {audience("title", t("workspaceGroupsRoute.titleAccess"))}
        </> : audience("audience", t("workspaceGroupsRoute.rankingAccess"))}
      </>}
      <footer>
        <button type="button" disabled={saving} onClick={onClose}>{t("agentRunRow.cancel")}</button>
        {needsReload ? <button type="button" className="isPrimary" onClick={reload}>{t("agentRunRow.reload")}</button> : null}
        {target && <button type="submit" className="isPrimary" disabled={saving || needsReload || !changed}>{t("modelSettings.save")}</button>}
      </footer>
    </form>
  </WorkspaceDialog>;
}
