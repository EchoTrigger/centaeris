import { t } from "../i18n";
import { useTranslation } from "../i18n";
import { lazy, Suspense, useCallback, useEffect, useState } from "react";
import { Tabs } from "@centaeris/ui/primitives/tabs";
import { GroupFeatures } from "../components/GroupFeatures";
import { GroupChatPolicy } from "../components/GroupChatPolicy";
import { Plus, Trash2, UsersRound } from "lucide-react";
import { Link, Navigate, useNavigate, useRouteLoaderData, useSearchParams } from "react-router";
import { ApiError, apiJson, jsonOptions } from "../api";
import { memberLabel, withRuleLabels } from "../memberLabel";
import { ConfirmDialog } from "../components/ConfirmDialog";
import { ModelPermissionsDialog } from "../components/ModelAudience";
import { ShellPage } from "../shell/ShellPage";
import { redirectAfterWorkspaceNotFound } from "../workspaceAccess";
import "./IdentityGroups.css";

const IdentityGroupRulesPage = lazy(() => import("./IdentityGroupRulesPage"));
const IdentityManagedGroup = lazy(() => import("./IdentityManagedGroup"));

const ADMIN_ROLES = new Set(["owner", "admin"]);
const ERRORS = () => ({
  workspace_group_name_exists: t("workspaceGroupsRoute.aGroupWithThisNameAlreadyExistsInThis"),
  workspace_group_name_unchanged: t("workspaceGroupsRoute.theGroupNameHasNotChanged"),
  workspace_system_group_immutable: t("workspaceGroupsRoute.systemDynamicGroupsCannotBeModified"),
  workspace_group_not_found: t("workspaceGroupsRoute.thisGroupNoLongerExists"),
  workspace_member_not_found: t("workspaceGroupsRoute.membershipHasChanged"),
});

function errorText(error) {
  const message = error instanceof Error ? error.message : String(error);
  return ERRORS()[message] || message;
}

function roleLabel(role) {
  return { owner: t("workspaceChooserRoute.owner"), admin: t("invitationActivationRoute.administrator"), member: t("invitationActivationRoute.member") }[role] || role;
}

export default function WorkspaceGroupsRoute({ embedded = false, onModelsChanged } = {}) {
  const { t } = useTranslation();
  const { workspace } = useRouteLoaderData("workspace");
  const navigate = useNavigate();
  const base = `/w/${encodeURIComponent(workspace.id)}`;
  const canManageWorkspace = ADMIN_ROLES.has(workspace.role);
  const [groups, setGroups] = useState(null);
  const [members, setMembers] = useState(null);
  const [selectedId, setSelectedId] = useState("");
  const selected = groups?.find((group) => group.id === selectedId) || null;
  const [groupMemberIds, setGroupMemberIds] = useState(new Set());
  const [loading, setLoading] = useState(true);
  const [rosterLoading, setRosterLoading] = useState(false);
  const [pageError, setPageError] = useState("");
  const [notice, setNotice] = useState(null);
  const [creating, setCreating] = useState(false);
  const [createName, setCreateName] = useState("");
  const [renameName, setRenameName] = useState("");
  const [renaming, setRenaming] = useState(false);
  const [busyKeys, setBusyKeys] = useState(() => new Set());
  const [deleteTarget, setDeleteTarget] = useState(null);
  const [editingPermissions, setEditingPermissions] = useState(false);
  const [featureDrafts, setFeatureDrafts] = useState({});
  const [policyDrafts, setPolicyDrafts] = useState({});
  const [permissionRevision, setPermissionRevision] = useState(0);
  const [params, setParams] = useSearchParams();
  const rulesTab = params.get("tab") === "rules";
  const [exclusion, setExclusion] = useState();
  const [excludeMember, setExcludeMember] = useState();
  const [denied, setDenied] = useState(false);

  useEffect(() => {
    if (!rulesTab || !params.has("ruleId")) setExclusion(undefined);
    if (rulesTab) setExcludeMember(undefined);
  }, [rulesTab, params]);

  function setBusy(key, busy) {
    setBusyKeys((current) => {
      const next = new Set(current);
      if (busy) next.add(key);
      else next.delete(key);
      return next;
    });
  }

  const lostAccess = useCallback(() => setDenied(true), []);

  useEffect(() => {
    // Unmount any dirty rule editor and its navigation blocker before redirecting.
    if (denied) void redirectAfterWorkspaceNotFound({ id: workspace.id, name: workspace.name }, navigate);
  }, [denied, navigate, workspace.id, workspace.name]);

  const load = useCallback(async () => {
    setLoading(true);
    setPageError("");
    try {
      const [groupResult, memberResult] = await Promise.all([
        apiJson(`/api/workspaces/${encodeURIComponent(workspace.id)}/groups`),
        apiJson(`/api/workspaces/${encodeURIComponent(workspace.id)}/members`),
      ]);
      if (!Array.isArray(groupResult.groups) || !Array.isArray(memberResult.members)) throw new Error("workspace_groups_invalid");
      const nextGroups = groupResult.groups;
      setGroups(nextGroups);
      setMembers(withRuleLabels(memberResult.members));
      setSelectedId((current) => nextGroups.some((group) => group.id === current) ? current : (nextGroups[0]?.id || ""));
    } catch (error) {
      if (error instanceof ApiError && error.message === "workspace_not_found") await lostAccess();
      else setPageError(errorText(error));
    } finally {
      setLoading(false);
    }
  }, [lostAccess, workspace.id]);

  useEffect(() => {
    if (canManageWorkspace && !rulesTab) void load();
  }, [canManageWorkspace, load, rulesTab]);

  useEffect(() => {
    if (rulesTab || !selectedId || loading) {
      setGroupMemberIds(new Set());
      return undefined;
    }
    let current;
    function refreshRoster() {
      current?.abort();
      current = new AbortController();
      const { signal } = current;
      setRosterLoading(true);
      apiJson(`/api/workspaces/${encodeURIComponent(workspace.id)}/groups/${encodeURIComponent(selectedId)}/members`, { signal })
        .then((result) => {
          if (signal.aborted) return;
          if (!Array.isArray(result.members)) throw new Error("workspace_group_members_invalid");
          setGroupMemberIds(new Set(result.members.map((member) => member.membershipId)));
        })
        .catch(async (error) => {
          if (signal.aborted) return;
          if (error instanceof ApiError && error.message === "workspace_not_found") await lostAccess();
          else {
            setNotice({ kind: "error", text: errorText(error) });
            if (error instanceof ApiError && error.message === "workspace_group_not_found") await load();
          }
        })
        .finally(() => { if (!signal.aborted) setRosterLoading(false); });
    }
    refreshRoster();
    if (selected?.identityManaged) window.addEventListener("focus", refreshRoster);
    return () => {
      current.abort();
      window.removeEventListener("focus", refreshRoster);
    };
  }, [load, loading, lostAccess, selectedId, selected?.identityManaged, workspace.id, rulesTab]);

  useEffect(() => {
    if (!notice) return undefined;
    const timeout = window.setTimeout(() => setNotice(null), 4200);
    return () => window.clearTimeout(timeout);
  }, [notice]);

  async function handleError(error) {
    if (error instanceof ApiError && error.message === "workspace_not_found") {
      await lostAccess();
      return;
    }
    if (error instanceof ApiError && [404, 409].includes(error.status)) await load();
    setNotice({ kind: "error", text: errorText(error) });
  }

  async function createGroup(event) {
    event.preventDefault();
    const key = "create";
    setBusy(key, true);
    try {
      const result = await apiJson(`/api/workspaces/${encodeURIComponent(workspace.id)}/groups`, jsonOptions("POST", { name: createName }));
      const group = result.group;
      setGroups((items) => [...items, group]);
      setSelectedId(group.id);
      setCreateName("");
      setCreating(false);
      setNotice({ kind: "success", text: t("workspaceGroupsRoute.createdGroupValue", { value1: group.name }) });
    } catch (error) {
      await handleError(error);
    } finally {
      setBusy(key, false);
    }
  }

  async function renameGroup(event) {
    event.preventDefault();
    const selected = groups.find((group) => group.id === selectedId);
    if (!selected) return;
    const key = `rename:${selected.id}`;
    setBusy(key, true);
    try {
      const result = await apiJson(`/api/workspaces/${encodeURIComponent(workspace.id)}/groups/${encodeURIComponent(selected.id)}`, jsonOptions("PATCH", { name: renameName }));
      const group = result.group;
      setGroups((items) => items.map((item) => item.id === group.id ? group : item));
      setRenaming(false);
      setNotice({ kind: "success", text: t("workspaceGroupsRoute.groupRenamedToValue", { value1: group.name }) });
    } catch (error) {
      await handleError(error);
    } finally {
      setBusy(key, false);
    }
  }

  async function toggleMember(member) {
    const group = groups.find((item) => item.id === selectedId);
    if (!group || group.kind !== "custom" || group.identityManaged) return;
    const included = groupMemberIds.has(member.membershipId);
    const key = `member:${member.membershipId}`;
    setBusy(key, true);
    try {
      const result = await apiJson(
        `/api/workspaces/${encodeURIComponent(workspace.id)}/groups/${encodeURIComponent(group.id)}/members/${encodeURIComponent(member.membershipId)}`,
        { method: included ? "DELETE" : "PUT" },
      );
      if (result.ok !== true) throw new Error("workspace_group_member_result_invalid");
      setGroupMemberIds((current) => {
        const next = new Set(current);
        if (included) next.delete(member.membershipId);
        else next.add(member.membershipId);
        return next;
      });
    } catch (error) {
      await handleError(error);
    } finally {
      setBusy(key, false);
    }
  }

  async function deleteGroup() {
    if (!deleteTarget) return;
    const target = deleteTarget;
    const key = `delete:${target.id}`;
    setBusy(key, true);
    try {
      const result = await apiJson(`/api/workspaces/${encodeURIComponent(workspace.id)}/groups/${encodeURIComponent(target.id)}`, { method: "DELETE" });
      if (result.ok !== true) throw new Error("workspace_group_delete_result_invalid");
      const remaining = groups.filter((group) => group.id !== target.id);
      setGroups(remaining);
      setSelectedId(remaining[0]?.id || "");
      setDeleteTarget(null);
      setNotice({ kind: "success", text: t("workspaceGroupsRoute.valueWasDeleted", { value1: target.name }) });
    } catch (error) {
      await handleError(error);
    } finally {
      setBusy(key, false);
    }
  }

  if (!canManageWorkspace) return <Navigate replace to={`${base}/app`} state={{ workspaceNotice: t("settingsRoute.youDoNotHaveAccessToWorkspaceSettings") }} />;
  if (denied) return null;
  const deleteBusy = deleteTarget ? busyKeys.has(`delete:${deleteTarget.id}`) : false;

  const content = <>
    <div className={`shWorkspaceSettingsPage ${embedded ? "isEmbedded" : ""}`}>
      <header className="shWorkspaceSettingsHeader">
        <div><span>{workspace.name}</span><h1>{t("settingsRoute.groups")}</h1></div>
        {!rulesTab && <button type="button" className="shPrimaryButton" disabled={loading || Boolean(pageError)}
          onClick={() => { setNotice(null); setEditingPermissions(true); }}>
          {t("workspaceGroupsRoute.modelPermissions")}
        </button>}
      </header>
      <nav className="shWorkspaceSettingsTabs" aria-label={t("workspaceGroupsRoute.permissionSettings")}>
        <Link to={`${base}/settings/members`}>{t("workspaceGroupsRoute.membersAndInvitations")}</Link>
        {rulesTab ? <Link to={`${base}/settings/groups`}>{t("settingsRoute.groups")}</Link>
          : <span className="isActive" aria-current="page">{t("settingsRoute.groups")}</span>}
        {rulesTab ? <span className="isActive" aria-current="page">{t("identityGroups.title")}</span>
          : <Link to={`${base}/settings/groups?tab=rules`}>{t("identityGroups.title")}</Link>}
      </nav>

      {rulesTab ? <Suspense fallback={<p role="status">{t("identityGroups.checking")}</p>}><IdentityGroupRulesPage key={workspace.id} workspaceId={workspace.id} onLostAccess={lostAccess} onChanged={onModelsChanged}
        exclusion={exclusion} clearExclusion={() => setExclusion(undefined)} /></Suspense> : <>
      {loading ? <div className="shWorkspaceSettingsState" aria-live="polite">{t("workspaceGroupsRoute.loadingGroups")}</div> : null}
      {!loading && pageError ? <div className="shWorkspaceSettingsState isError" role="alert">{t("workspaceGroupsRoute.unableToLoadGroups")}{pageError}<button type="button" onClick={() => void load()}>{t("router.reloadPage")}</button></div> : null}
      {!loading && !pageError && groups && members ? <div className="shWorkspaceGroupLayout">
        <aside aria-label={t("workspaceGroupsRoute.groupList")}>
          <header><button type="button" aria-label={t("workspaceGroupsRoute.newGroup")} onClick={() => setCreating(true)}><Plus aria-hidden="true" /></button></header>
          {creating ? <form onSubmit={createGroup}><input autoFocus maxLength={160} required aria-label={t("workspaceGroupsRoute.newGroupName")} value={createName} onChange={(event) => setCreateName(event.target.value)} /><span><button type="button" onClick={() => { setCreating(false); setCreateName(""); }}>{t("agentRunRow.cancel")}</button><button type="submit" disabled={busyKeys.has("create") || !createName.trim()}>{t("libraryRoute.create")}</button></span></form> : null}
          <nav>
            {groups.map((group) => (
              <button key={group.id} type="button" aria-current={group.id === selectedId ? "true" : undefined}
                onClick={() => { setSelectedId(group.id); setRenaming(false); setExcludeMember(undefined); }}>
                <span><UsersRound aria-hidden="true" />{group.name}</span>
                <small>{group.kind === "all_members" ? t("libraryRoute.system") : group.identityManaged ? t("identityGroups.managed") : t("workspaceGroupsRoute.custom")}</small>
              </button>
            ))}
          </nav>
        </aside>

        <section className="shWorkspaceGroupDetail">
          {selected ? <>
            <header>
              <div>{renaming ? <form onSubmit={renameGroup}><input autoFocus maxLength={160} required aria-label={t("workspaceGroupsRoute.groupName")} value={renameName} onChange={(event) => setRenameName(event.target.value)} /><button type="button" onClick={() => setRenaming(false)}>{t("agentRunRow.cancel")}</button><button type="submit" disabled={busyKeys.has(`rename:${selected.id}`) || !renameName.trim()}>{t("modelSettings.save")}</button></form> : <><h2>{selected.name}</h2><p>{selected.kind === "all_members" ? t("workspaceGroupsRoute.automaticallyIncludesAllCurrentlyActiveMembers") : t("workspaceGroupsRoute.valueMembers", { value1: groupMemberIds.size })}</p></>}</div>
              {selected.kind === "custom" && !renaming ? <span><button type="button" onClick={() => { setRenameName(selected.name); setRenaming(true); }}>{t("appRoute.rename")}</button>{!selected.identityManaged && <button className="groupDelete" type="button" aria-label={t("workspaceGroupsRoute.deleteValue", { value1: selected.name })} onClick={() => setDeleteTarget(selected)}><Trash2 aria-hidden="true" />{t("appRoute.delete")}</button>}</span> : null}
            </header>
            <Tabs.Root key={selected.id} defaultValue="members">
              <Tabs.List className="groupSections" aria-label={selected.name}>
                <Tabs.Tab value="members">{t("chatPolicy.members")}</Tabs.Tab>
                <Tabs.Tab value="chat">{t("workspaceGroupsRoute.chatAccess")}</Tabs.Tab>
                <Tabs.Tab value="features">{t("groupFeatures.title")}</Tabs.Tab>
              </Tabs.List>
              <Tabs.Panel value="members">
                {selected.identityManaged && <Suspense fallback={<p role="status">{t("identityGroups.checking")}</p>}><IdentityManagedGroup key={selected.id} workspaceId={workspace.id}
                  groupId={selected.id} member={excludeMember} onLostAccess={lostAccess}
                  onClose={() => setExcludeMember(undefined)}
                  onMissing={() => {
                    setExcludeMember(undefined);
                    setNotice({ kind: "error", text: t("identityGroups.changed") });
                    void load();
                  }}
                  onSelect={(ruleId, member) => {
                    setExclusion({ ruleId, groupId: selected.id, membershipId: member.membershipId, userId: member.userId, label: member.ruleLabel });
                    setParams({ tab: "rules", ruleId });
                  }}
                  onChanged={() => {
                    setNotice({ kind: "success", text: t("interface.saved") });
                    onModelsChanged?.();
                    void load();
                  }} /></Suspense>}
                {rosterLoading ? <div className="shWorkspaceSettingsState">{t("workspaceGroupsRoute.loadingGroupMembers")}</div> : <div className="settingsPanel settingsListPanel shWorkspaceGroupMembers">
                  {members.map((member) => {
                    const label = selected.identityManaged ? member.ruleLabel : memberLabel(member);
                    const checked = selected.kind === "all_members" || groupMemberIds.has(member.membershipId);
                    const rowBusy = busyKeys.has(`member:${member.membershipId}`);
                    if (selected.identityManaged) return <div className="igRoster" key={member.membershipId}>
                      <input type="checkbox" disabled aria-label={label} checked={checked} />
                      <span className="shWorkspaceMemberAvatar" aria-hidden="true">{label.slice(0, 1).toUpperCase()}</span>
                      <span><strong>{label}</strong><small>{roleLabel(member.role)}</small></span>
                      {checked && <button type="button" onClick={() => setExcludeMember(member)}>{t("identityGroups.excludeMember")}</button>}
                    </div>;
                    return <label key={member.membershipId}><input type="checkbox" checked={checked} disabled={selected.kind === "all_members" || rowBusy} onChange={() => void toggleMember(member)} /><span className="shWorkspaceMemberAvatar" aria-hidden="true">{label.slice(0, 1).toUpperCase()}</span><span><strong>{label}</strong><small>{roleLabel(member.role)}</small></span></label>;
                  })}
                </div>}
              </Tabs.Panel>
              <Tabs.Panel value="chat">
                <GroupChatPolicy key={permissionRevision} workspaceId={workspace.id} group={selected} groups={groups}
                  members={members.filter(member => selected.kind === "all_members" ||
                    (!rosterLoading && groupMemberIds.has(member.membershipId)))}
                  draft={policyDrafts[selected.id]}
                  onDraft={draft => setPolicyDrafts(current => ({ ...current, [selected.id]: draft }))}
                  onSaved={() => {
                    setNotice({ kind: "success", text: t("interface.saved") });
                    onModelsChanged?.();
                  }}
                  onLostAccess={lostAccess} />
              </Tabs.Panel>
              <Tabs.Panel value="features">
                <GroupFeatures workspaceId={workspace.id} groupId={selected.id}
                  allMembersId={groups.find(group => group.kind === "all_members")?.id}
                  draft={featureDrafts[selected.id]}
                  onDraft={draft => setFeatureDrafts(current => ({ ...current, [selected.id]: draft }))}
                  onSaved={() => setNotice({ kind: "success", text: t("interface.saved") })}
                  onLostAccess={lostAccess} />
              </Tabs.Panel>
            </Tabs.Root>
          </> : null}
        </section>
      </div> : null}
      </>}
    </div>
    {notice ? <div className={`shWorkspaceToast ${notice.kind === "error" ? "isError" : ""}`} role={notice.kind === "error" ? "alert" : "status"}>{notice.text}</div> : null}
    {editingPermissions && <ModelPermissionsDialog workspaceId={workspace.id} onLostAccess={lostAccess}
      onClose={() => setEditingPermissions(false)}
      onSaved={() => {
        setEditingPermissions(false);
        setPermissionRevision(current => current + 1);
        setNotice({ kind: "success", text: t("interface.saved") });
        onModelsChanged?.();
      }} />}
    <ConfirmDialog open={Boolean(deleteTarget)} title={t("workspaceGroupsRoute.deleteGroup", { name: deleteTarget?.name })} message={t("workspaceGroupsRoute.deleteHint")} busy={deleteBusy} onCancel={() => setDeleteTarget(null)} onConfirm={() => void deleteGroup()} />
  </>;
  return embedded ? content : <ShellPage>{content}</ShellPage>;
}
