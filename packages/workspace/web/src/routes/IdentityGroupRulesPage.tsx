import { Menu } from "@centaeris/ui/primitives/menu";
import { Ellipsis, Plus, Search } from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";
import { Link, useNavigate } from "react-router";
import { ApiError } from "../api";
import { ConfirmDialog } from "../components/ConfirmDialog";
import { useTranslation } from "../i18n";
import { redirectAfterWorkspaceNotFound } from "../workspaceAccess";
import { changeIdentityRule, listIdentityRules, type Rule, type RuleCatalog } from "./IdentityGroupApi";
import { IdentityGroupEditor } from "./IdentityGroupEditor";
import { ruleError } from "./IdentityGroupRules";
import "./IdentityGroups.css";

type Action = Rule["actions"][number];
type Workspace = { id: string; name: string };

function rows(catalog: RuleCatalog, query: string) {
  const groups = new Map(catalog.groups.map(g => [g.id, g.name]));
  const providers = new Map(catalog.providers.map(p => [p.id, p]));
  const term = query.trim().toLowerCase();
  return catalog.rules.map(rule => {
    const source = providers.get(rule.providerId);
    const condition = rule.condition;
    const targets = rule.targets.map(target => groups.get(target.groupId) ?? target.groupId);
    const criteria = condition.kind === "directory"
      ? source?.directoryGroups.find(g => g.id === condition.directoryGroupId)?.name
      : condition.kind === "cel" ? condition.expression
      : condition.conditions.map(c => [c.attribute, c.operator, ...c.values].join(" ")).join(" ");
    return { rule, source, targets, criteria };
  }).filter(({ rule, source, targets, criteria }) => !term ||
    [rule.name, source?.displayName, ...targets, criteria].some(value => value?.toLowerCase().includes(term)));
}

export function IdentityGroupRulesPage({ workspace }: { workspace: Workspace }) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const base = `/w/${encodeURIComponent(workspace.id)}/settings`;
  const [catalog, setCatalog] = useState<RuleCatalog>();
  const [failed, setFailed] = useState(false);
  const [query, setQuery] = useState("");
  const [editor, setEditor] = useState<Rule | "new">();
  const [deleting, setDeleting] = useState<Rule>();
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState("");
  const [error, setError] = useState<ReturnType<typeof ruleError>>();
  const pendingFocus = useRef<{ ruleId: string | null } | null>(null);
  const lostAccess = useCallback(() => {
    void redirectAfterWorkspaceNotFound({ id: workspace.id, name: workspace.name }, navigate);
  }, [workspace.id, workspace.name, navigate]);

  const load = useCallback(async (signal?: AbortSignal) => {
    setFailed(false);
    setError(undefined);
    try {
      const data = await listIdentityRules(workspace.id, signal);
      if (!signal?.aborted) {
        setCatalog(data);
        const id = pendingFocus.current?.ruleId;
        if (id) setQuery(value => rows(data, value).some(row => row.rule.id === id) ? value : "");
      }
    } catch (reason) {
      if (signal?.aborted) return;
      if (reason instanceof ApiError && reason.message === "workspace_not_found") lostAccess();
      else { setFailed(true); setCatalog(undefined); }
    }
  }, [workspace.id, lostAccess]);

  useEffect(() => {
    const controller = new AbortController();
    void load(controller.signal);
    return () => controller.abort();
  }, [load]);

  useEffect(() => {
    if (!notice) return;
    const timer = window.setTimeout(() => setNotice(""), 3500);
    return () => window.clearTimeout(timer);
  }, [notice]);

  function focusButton(button: HTMLButtonElement | null, ruleId: string | null) {
    if (button && !button.disabled && pendingFocus.current?.ruleId === ruleId) {
      pendingFocus.current = null;
      button.focus();
    }
  }

  function close(refresh: boolean, id?: string) {
    setEditor(undefined);
    setError(undefined);
    if (refresh) {
      pendingFocus.current = id ? { ruleId: id } : null;
      setCatalog(undefined);
      if (id) setNotice(t("interface.saved"));
      void load();
    } else {
      pendingFocus.current = { ruleId: editor && editor !== "new" ? editor.id : null };
    }
  }

  async function act(rule: Rule, action: Action) {
    if (!catalog || busy || !rule.actions.includes(action)) return;
    setError(undefined);
    if (action === "edit" || action === "view") {
      setEditor(rule);
      return;
    }
    if (action === "delete" && !deleting) {
      setDeleting(rule);
      return;
    }
    setBusy(true);
    try {
      await changeIdentityRule(workspace.id, catalog.revision, rule.id, action);
      setDeleting(undefined);
      pendingFocus.current = { ruleId: action === "delete" ? null : rule.id };
      await load();
      setNotice(t(`identityGroups.${action}Done`, { name: rule.name }));
    } catch (reason) {
      if (reason instanceof ApiError && reason.message === "workspace_not_found") return lostAccess();
      if (!(reason instanceof ApiError)) await load();
      setDeleting(undefined);
      setError(ruleError(reason, catalog));
    } finally {
      setBusy(false);
    }
  }

  const visible = catalog ? rows(catalog, query) : [];
  const title = editor === "new" ? "addRule" : editor ? editor.actions.includes("edit") ? "editRule" : "viewRule" : "title";
  return <div className="shWorkspaceSettingsPage isEmbedded identityRulePage">
    <header className="shWorkspaceSettingsHeader modelPermissionsHeader">
      <div><span>{workspace.name}</span></div>
      <h1>{t(`identityGroups.${title}`)}</h1>
      {!editor && <button className="shPrimaryButton" type="button" ref={button => focusButton(button, null)}
        disabled={!catalog?.providers.length || busy || error?.refresh}
        onClick={() => { setError(undefined); setEditor("new"); }}>
        <Plus aria-hidden="true" />{t("identityGroups.addRule")}
      </button>}
    </header>
    <nav className="shWorkspaceSettingsTabs" aria-label={t("workspaceGroupsRoute.permissionSettings")}>
      <Link to={`${base}/members`}>{t("workspaceGroupsRoute.membersAndInvitations")}</Link>
      <Link to={`${base}/groups`}>{t("settingsRoute.groups")}</Link>
      <span className="isActive" aria-current="page">{t("identityGroups.title")}</span>
    </nav>
    {failed ? <div className="shWorkspaceSettingsState isError" role="alert">{t("identityGroups.loadFailed")}
      <button type="button" onClick={() => void load()}>{t("router.reloadPage")}</button>
    </div> : !catalog ? <div className="shWorkspaceSettingsState" role="status">{t("agentChat.loading")}</div>
      : editor ? <IdentityGroupEditor workspaceId={workspace.id} rule={editor === "new" ? undefined : editor}
        catalog={catalog} onClose={() => close(false)} onSaved={id => close(true, id)}
        onReload={() => close(true)} onLostAccess={lostAccess} />
      : <>
        <label className="identityRuleSearch">
          <Search aria-hidden="true" />
          <input type="search" value={query} aria-label={t("identityGroups.searchRules")}
            placeholder={t("identityGroups.searchRules")} onChange={e => setQuery(e.target.value)} />
        </label>
        {error && <p role="alert">{error.message}
          {error.refresh && <button type="button" onClick={() => { setCatalog(undefined); void load(); }}>{t("router.reloadPage")}</button>}
        </p>}
        {!visible.length ? <div className="shWorkspaceSettingsEmpty">{t(catalog.rules.length ? "identityGroups.noResults" :
          catalog.providers.length ? "identityGroups.empty" : "identityGroups.noSources")}</div>
          : <table className="identityRuleList">
            <thead><tr>
              <th>{t("identityGroups.name")}</th><th>{t("identityGroups.status")}</th>
              <th>{t("identityGroups.source")}</th><th>{t("identityGroups.targets")}</th><th />
            </tr></thead>
            <tbody>{visible.map(({ rule, source, targets }) => {
              const open = rule.actions.find(a => a === "view" || a === "edit");
              return <tr key={rule.id}>
                <td><button type="button" ref={button => focusButton(button, rule.id)}
                  disabled={!open || busy || error?.refresh} onClick={() => open && void act(rule, open)}>{rule.name}</button></td>
                <td><span className={rule.status === "active" ? "identityRuleActive" : undefined}>
                  {t(`identityGroups.${rule.status}`)}
                </span></td>
                <td>{source?.displayName ?? rule.providerId}</td>
                <td>{targets.join(", ")}</td>
                <td><Menu.Root>
                  <Menu.Trigger disabled={busy || error?.refresh} aria-label={t("identityGroups.actions", { name: rule.name })}
                    onClick={event => {
                      // Base UI handles the press on mousedown but misses the duplicate click for an empty pointer type.
                      if (event.detail > 0 && "pointerType" in event.nativeEvent && event.nativeEvent.pointerType === "") {
                        event.preventBaseUIHandler();
                      }
                    }}>
                    <Ellipsis aria-hidden="true" />
                  </Menu.Trigger>
                  <Menu.Portal><Menu.Positioner className="catalogMenuPositioner" align="end" sideOffset={4}>
                    <Menu.Popup className="catalogMenu libraryCreateMenu">
                      {rule.actions.map(action => <Menu.Item key={action} className="catalogMenuItem"
                        onClick={() => void act(rule, action)}>{t(`identityGroups.${action}`)}</Menu.Item>)}
                    </Menu.Popup>
                  </Menu.Positioner></Menu.Portal>
                </Menu.Root></td>
              </tr>;
            })}</tbody>
          </table>}
      </>}
    {notice && <div role="status" className="shWorkspaceToast">{notice}</div>}
    <ConfirmDialog open={!!deleting} title={t("identityGroups.deleteRule", { name: deleting?.name })}
      message={t("identityGroups.deleteMessage")} permanentDelete busy={busy}
      onCancel={() => setDeleting(undefined)} onConfirm={() => { if (deleting) void act(deleting, "delete"); }} />
  </div>;
}
