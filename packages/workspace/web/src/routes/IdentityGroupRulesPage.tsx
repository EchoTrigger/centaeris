import { Menu } from "@centaeris/ui/primitives/menu";
import { ChevronLeft, Ellipsis, Plus } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { useNavigate, useSearchParams } from "react-router";
import { WorkspaceDialog } from "../components/WorkspaceDialog";
import { useTranslation } from "../i18n";
import { ActionDialog, actions } from "./IdentityGroupActions";
import { type Context, useDetails, useEditorData, useMemberRules, useMembers, useMissing, useRuleIndex, useSearch } from "./IdentityGroupApi";
import { RuleEditor } from "./IdentityGroupEditor";
import { type Action, type Item, type MemberRules, type RuleDetails, type RuleIndex, type RuleOptions, ruleGroups } from "./IdentityGroupRules";
import { RuleTest } from "./IdentityGroupTest";
import { ErrorNotice, Expiry, RuleChanges, RuleComparison, Status } from "./IdentityGroupViews";
import "./IdentityRuleDetails.css";

type Exclusion = Pick<MemberRules, "membershipId" | "userId" | "groupId"> & { ruleId: string; label: string };
type Filter = { query: string; state: string; source: string };
type Choices = { item: Item; open: (view: string) => void; act: (value: Action, opener?: HTMLButtonElement | null) => void };
const all: Filter = { query: "", state: "", source: "" };

function Options({ item, open, act, restore }: Choices & { restore: boolean }) {
  const { t } = useTranslation();
  const trigger = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    if (restore) trigger.current?.focus({ preventScroll: true });
  }, [restore]);
  return <Menu.Root>
    <Menu.Trigger ref={trigger} aria-label={t("identityGroups.options", { name: item.name })}>
      <Ellipsis aria-hidden="true" />
    </Menu.Trigger>
    <Menu.Portal>
      <Menu.Positioner className="catalogMenuPositioner" side="bottom" align="end" sideOffset={6}>
        <Menu.Popup className="catalogMenu libraryCreateMenu">
          <Menu.Item className="catalogMenuItem" onClick={() => open("view")}>{t("identityGroups.view")}</Menu.Item>
          {item.availableActions.includes("test") && <Menu.Item className="catalogMenuItem" onClick={() => open("test")}>{t("identityGroups.test")}</Menu.Item>}
          {item.availableActions.includes("edit") && <Menu.Item className="catalogMenuItem" onClick={() => open("edit")}>{t("identityGroups.edit")}</Menu.Item>}
          {actions(item).map(action => <Menu.Item className="catalogMenuItem" key={action.intent}
            onClick={() => act(action, trigger.current)}>{t("identityGroups." + action.intent)}</Menu.Item>)}
        </Menu.Popup>
      </Menu.Positioner>
    </Menu.Portal>
  </Menu.Root>;
}

function RuleList({ context, index, filter, change, open, act, focus, fromMenu, refresh }: {
  context: Context; index: RuleIndex; filter: Filter; change: (state: Filter) => void; refresh: () => void;
  open: (view: string, ruleId?: string, menu?: boolean) => void; act: Choices["act"]; focus: string; fromMenu: boolean;
}) {
  const { t } = useTranslation();
  const query = filter.query.trim();
  const search = useSearch(context, index.revision, index.rules.length ? query : "");
  const providerNames = new Map(index.rules.map(({ source }) => [source.id, source.displayName]));
  const visible = index.rules.filter(item => {
    if ((filter.state && item.state !== filter.state) || (filter.source && item.source.id !== filter.source)) return false;
    if (!query || search.data?.has(item.ruleId)) return true;
    const values = [item.name, item.publishedName, item.source.displayName, t("identityGroups." + item.state), ...ruleGroups(item).map(target => target.name)];
    return values.some(text => text?.toLocaleLowerCase().includes(query.toLocaleLowerCase()));
  });
  const initial = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    if (focus) initial.current?.focus();
  }, [focus]);

  return <>
    <div className="igTools">
      <input type="search" aria-label={t("identityGroups.search")} placeholder={t("identityGroups.search")}
        value={filter.query} onChange={e => change({ ...filter, query: e.target.value })} />
      <select aria-label={t("identityGroups.state")} value={filter.state} onChange={e => change({ ...filter, state: e.target.value })}>
        <option value="">{t("identityGroups.allStates")}</option>
        <option value="active">{t("identityGroups.active")}</option>
        <option value="inactive">{t("identityGroups.inactive")}</option>
      </select>
      <select aria-label={t("identityGroups.source")} value={filter.source} onChange={e => change({ ...filter, source: e.target.value })}>
        <option value="">{t("identityGroups.allSources")}</option>
        {Array.from(providerNames, ([id, name]) => <option key={id} value={id}>{name}</option>)}
      </select>
      {index.availableActions.includes("create") &&
        <button ref={focus === "create" ? initial : undefined} type="button" className="shPrimaryButton" onClick={() => open("create")}>
          <Plus aria-hidden="true" />{t("identityGroups.addRule")}
        </button>}
    </div>
    {index.blockedActions.map(block => <p key={block.action}>{t("identityGroups." + block.reason)}</p>)}
    <ErrorNotice error={search.error} retry={search.error?.stale ? refresh : search.reload} />
    {!visible.length ? !search.error && <p className="igEmpty" role="status">
      {t(search.loading ? "identityGroups.checking" : index.rules.length ? "identityGroups.noResults" : "identityGroups.empty")}
    </p>
      : <div className="igTable">
        <table className="igList">
          <thead><tr>{["name", "source", "assign", "state", "actions"].map(key =>
            <th scope="col" key={key}>{t("identityGroups." + key)}</th>)}</tr></thead>
          <tbody>{visible.map(item => {
            const { ruleId } = item;
            return <tr key={ruleId}>
              <th scope="row">
                <button type="button" ref={!fromMenu && focus === ruleId ? initial : undefined} className="igName" onClick={() => open("view", ruleId)}>
                  {item.name}
                </button>
              </th>
              <td><span className="igListLabel" aria-hidden="true">{t("identityGroups.source")}</span>{item.source.displayName}</td>
              <td><span className="igListLabel" aria-hidden="true">{t("identityGroups.assign")}</span>
                {item.candidateTargets.map(target => target.name).join(t("identityGroups.separator"))}</td>
              <td><Status item={item} compact /></td>
              <td><Options item={item} open={view => open(view, ruleId, true)} act={act} restore={fromMenu && focus === ruleId} /></td>
            </tr>;
          })}</tbody>
        </table>
      </div>}
  </>;
}

type GroupContext = { groupId: string; label: string; onBack: () => void; onActivated?: () => void };
type Focus = Action["intent"] | "edit" | "exclude";

function Detail({ context, detail, back, edit, act, refresh, test, exclude, exclusionStatus, restore, message, backLabel }: {
  context: Context; detail: RuleDetails; back: () => void; refresh: () => void; test: boolean; exclude?: Exclusion;
  exclusionStatus?: MemberRules["sources"][number]["exclusionStatus"]; restore?: Focus; message: string; backLabel: string;
  edit: (exclude: boolean) => void; act: (action: Action, exclude?: boolean) => void;
}) {
  const { t } = useTranslation();
  const { summary, candidate } = detail;
  const { ruleId, retained, availableActions } = summary;
  const [load, setLoad] = useState(false);
  const members = useMembers(context, load);
  const target = useRef<HTMLDivElement>(null);
  const limitReached = exclusionStatus === "limitReached";
  const excluded = exclusionStatus === "excluded" || (!!exclude && candidate.excludedUserIds.includes(exclude.userId));
  const stop = exclusionStatus === "deactivateFirst" && availableActions.includes("deactivate");
  const canExclude = !excluded && (stop || (exclusionStatus === "available" && availableActions.includes("edit")));
  const controls = actions(summary).filter(action => action.intent !== "deactivate" || !(limitReached || excluded));
  useEffect(() => {
    if (test && !restore) target.current?.querySelector<HTMLElement>("input,button")?.focus();
  }, [test, restore]);

  return <WorkspaceDialog title={summary.name} onClose={back} wide className="igDialog igRuleDialog">
    <div className="ig igRuleBody">
      <div className="igRuleMeta">
        <Status item={summary} />
        <button type="button" className="igName" onClick={back}><ChevronLeft aria-hidden="true" />{backLabel}</button>
      </div>
      {message && <div role="status" className="igNotice">{t("identityGroups." + message)}</div>}
      <Expiry retention={retained} />
      {exclude && summary.publication === "changed"
        ? <RuleComparison detail={detail} rule={candidate} previous={detail.published} members={members.data} />
        : <>
          <RuleComparison variant="candidate" detail={detail} rule={candidate} members={members.data} />
          <RuleChanges detail={detail} members={members.data} />
        </>}
      {limitReached && <p role="status">{t("identityGroups.exclusionLimit")}</p>}
      {exclude && canExclude && <div className="igRuleExclude">
        <p>{t("identityGroups.excludeScope", { name: exclude.label })}</p>
        <button type="button" autoFocus={restore === "exclude"}
          onClick={() => stop ? act({ intent: "deactivate", ruleId }, true) : edit(true)}>
          {t("identityGroups.excludeHere")}
        </button>
      </div>}
      <ErrorNotice error={members.error} retry={members.reload} />
      {availableActions.includes("test") && <div ref={target}>
        <RuleTest context={context} detail={detail} ruleId={ruleId} rule={candidate} refresh={refresh}
          members={members.data} loadMembers={() => setLoad(true)} enabled />
      </div>}
    </div>
    <footer>
      {availableActions.includes("edit") &&
        <button type="button" autoFocus={restore === "edit"} onClick={() => edit(false)}>{t("identityGroups.edit")}</button>}
      {controls.map(action => <button type="button" key={action.intent} autoFocus={restore === action.intent}
        className={action.intent === "activate" ? "isPrimary" : undefined} onClick={() => act(action)}>
        {t("identityGroups." + action.intent)}
      </button>)}
    </footer>
  </WorkspaceDialog>;
}

export default function IdentityGroupRulesPage({ origin: groupContext, exclusion, clearExclusion, ...props }: Context & {
  origin?: GroupContext; exclusion?: Exclusion; clearExclusion: () => void;
}) {
  const { t } = useTranslation();
  const optionsCache = useRef<RuleOptions>(undefined);
  const context = { ...props, optionsCache };
  const [params, navigate] = useSearchParams();
  const navigateHistory = useNavigate();
  const ruleId = params.get("ruleId") || undefined;
  const mode = params.get("action");
  const exclude = exclusion && exclusion.ruleId === ruleId ? exclusion : undefined;
  const [pending, setPending] = useState<{ action: Action; params: URLSearchParams; excluding: boolean }>();
  const action = pending?.params === params ? pending.action : undefined;
  const opener = useRef<HTMLButtonElement | null>(null);
  const [listSource, setListSource] = useState<"list" | "menu">();
  const [detailFocus, setDetailFocus] = useState<Focus>();
  const [fromDetail, setFromDetail] = useState(false);
  const [prefill, setPrefill] = useState(false);
  const [filter, setFilter] = useState(all);
  const [focus, setFocus] = useState("");
  const [message, setMessage] = useState("");

  // Keep a browsed list mounted behind its dialog. Deep links and group
  // entries need only the requested rule, never a second workspace-wide read.
  const listing = !ruleId && mode !== "create";
  const index = useRuleIndex(context, !ruleId || !!listSource, listing && !action);
  const create = !ruleId && mode === "create" && !!index.data?.availableActions.includes("create");
  const edit = !!ruleId && mode === "edit";
  const form = useEditorData(context, edit || create, ruleId, index.data?.revision);
  const view = useDetails(context, edit ? undefined : ruleId, !action);
  const detail = form.data?.detail ?? view.data;
  const source = useMemberRules(context, exclude, !action && !edit);
  const loading = (!ruleId && index.loading) || view.loading || form.loading || source.loading;
  const error = (!ruleId ? index.error : undefined) ?? view.error ?? form.error ?? source.error;
  const backLabel = groupContext?.label ?? t("identityGroups.backToRules");

  function open(view: string, id?: string, replace = false) {
    const next = new URLSearchParams({ tab: "rules" });
    if (groupContext) {
      next.set("groupId", groupContext.groupId);
      const section = params.get("section");
      if (section) next.set("section", section);
    }
    if (id) next.set("ruleId", id);
    if (view && view !== "view") next.set("action", view);
    navigate(next, { replace, preventScrollReset: true });
  }
  function back() {
    if (groupContext) groupContext.onBack();
    else if (listSource) void navigateHistory(-1);
    else open("", undefined, true);
  }
  useMissing(ruleId ? error : undefined, () => {
    clearExclusion();
    setMessage("changed");
    index.reload();
    back();
  });
  function act(next: Action, excluding = false) {
    if (ruleId) setDetailFocus(excluding ? "exclude" : next.intent);
    setPending({ action: next, params, excluding });
  }
  function closeAction() {
    const button = opener.current;
    opener.current = null;
    setPending(undefined);
    if (button) requestAnimationFrame(() => button.focus({ preventScroll: true }));
  }
  function refresh() {
    opener.current = null;
    setPending(undefined);
    index.reload();
    view.reload();
    form.reload();
    source.reload();
  }
  function editFromDetail(excluding: boolean) {
    setDetailFocus(excluding ? "exclude" : "edit");
    setFromDetail(true);
    setPrefill(excluding);
    open("edit", ruleId, !!groupContext);
  }
  function leaveEditor() {
    if (groupContext && fromDetail) open("view", ruleId, true);
    else if (fromDetail) void navigateHistory(-1);
    else back();
  }
  function saved(id: string) {
    setFocus(id);
    setPrefill(false);
    setMessage("saved");
    if (groupContext) open("view", id, true);
    else {
      setFilter(all);
      setListSource("list");
      leaveEditor();
    }
    refresh();
  }
  function finished() {
    if (!action) return;
    const { intent } = action;
    if ("ruleId" in action) setFocus(action.ruleId);
    setMessage(intent + "Done");
    setDetailFocus(undefined);
    context.onChanged?.();
    if (intent === "activate" && exclude && groupContext?.onActivated &&
        detail?.candidate.excludedUserIds.includes(exclude.userId)) {
      groupContext.onActivated();
      return;
    }
    if (intent === "delete" && ruleId) {
      clearExclusion();
      back();
    } else if (intent === "deactivate" && pending?.excluding && exclude) {
      editFromDetail(true);
    }
    refresh();
  }
  const highlighted = index.data?.rules.find(row => row.ruleId === focus);
  const actionId = action && "ruleId" in action ? action.ruleId : undefined;
  const item = detail?.summary.ruleId === actionId ? detail?.summary : index.data?.rules.find(row => row.ruleId === actionId);
  const revision = detail?.revision ?? index.data?.revision;
  const selection = source.data?.sources.find(row => row.ruleId === ruleId);
  const blocked = exclude && detail && (source.data?.revision !== detail.revision || !selection ||
    selection.exclusionStatus === "unavailable");
  // A stop or a concurrent save may have changed the exclusion while opening
  // the editor. Keep the fresh detail visible without prefilling a stale edit.
  const skipPrefill = edit && prefill && exclude && (selection?.exclusionStatus !== "available" ||
    detail?.candidate.excludedUserIds.includes(exclude.userId));
  const list = !!(listSource && ruleId && !form.data?.options);
  const createBlocked = !ruleId && mode === "create" && !create && index.data?.blockedActions[0];
  const unavailable = createBlocked ? createBlocked.reason : "changed";
  const failure = error ?? (createBlocked || blocked ? { message: t("identityGroups." + unavailable) } : undefined);
  const status = loading ? <p role="status">{t("identityGroups.checking")}</p>
    : failure ? <ErrorNotice error={failure} retry={refresh} /> : null;
  const confirming = action && item && revision && <ActionDialog context={context} action={action} revision={revision}
    item={item} name={item.name} refresh={refresh} onDone={finished} onClose={closeAction} />;

  if (form.data?.options && !skipPrefill && !status) return <div className="ig">
    <RuleEditor key={ruleId ?? groupContext?.groupId ?? "new"} context={context} initial={form.data.options} detail={detail}
      initialTarget={create ? groupContext?.groupId : undefined} exclude={prefill ? exclude?.userId : undefined}
      cancel={leaveEditor} saved={saved} />
  </div>;
  return <>
    {(listing || list) && index.data && <div className="ig" aria-hidden={list || confirming ? true : undefined}>
      {listing && message && <div role="status" className="igNotice">
        {t("identityGroups." + message)}
        {message === "saved" && highlighted?.availableActions.includes("activate") &&
          <button type="button" onClick={() => act({ ruleId: highlighted.ruleId, intent: "activate" })}>
            {t("identityGroups.activate")}
          </button>}
      </div>}
      <RuleList context={context} index={index.data} filter={filter} change={setFilter} refresh={refresh}
        focus={listing ? focus : ""} fromMenu={listSource === "menu"} open={(view, id, menu) => {
          setListSource(menu ? "menu" : "list");
          setDetailFocus(undefined);
          setFocus(id ?? "create");
          setFromDetail(false);
          setPrefill(false);
          setMessage("");
          open(view, id);
        }} act={(value, trigger) => { opener.current = trigger ?? null; act(value); }} />
    </div>}
    {status && (ruleId || groupContext || mode === "create" ? <WorkspaceDialog
      title={t(mode === "create" ? "identityGroups.addRule" : "identityGroups.view")} onClose={back} className="igDialog">
      <div className="ig">{status}</div>
    </WorkspaceDialog> : status)}
    {!status && (confirming || (detail && <Detail key={detail.summary.ruleId} context={context} detail={detail}
      back={back} backLabel={backLabel} refresh={refresh} message={message} edit={editFromDetail} act={act}
      restore={detailFocus} test={mode === "test"} exclude={exclude} exclusionStatus={selection?.exclusionStatus} />))}
  </>;
}
