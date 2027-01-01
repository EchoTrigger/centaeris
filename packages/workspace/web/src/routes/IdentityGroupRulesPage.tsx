import { Menu } from "@centaeris/ui/primitives/menu";
import { ChevronLeft, Ellipsis, Plus } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { useSearchParams } from "react-router";
import { useTranslation } from "../i18n";
import { ActionDialog, actions } from "./IdentityGroupActions";
import { type Context, useDetails, useEditorData, useMemberRules, useMembers, useMissing, useRuleIndex, useSearch } from "./IdentityGroupApi";
import { RuleEditor } from "./IdentityGroupEditor";
import { type Action, type Item, type MemberRules, type RuleDetails, type RuleIndex, type RuleOptions, ruleGroups } from "./IdentityGroupRules";
import { RuleTest } from "./IdentityGroupTest";
import { ErrorNotice, Expiry, RuleComparison, Status } from "./IdentityGroupViews";

type Exclusion = Pick<MemberRules, "membershipId" | "userId" | "groupId"> & { ruleId: string; label: string };
type Filter = { query: string; state: string; source: string };
type Choices = { item: Item; open: (view: string) => void; act: (value: Action, opener?: HTMLButtonElement | null) => void };
const all: Filter = { query: "", state: "", source: "" };

function Options({ item, open, act, restore }: Choices & { restore: boolean }) {
  const { t } = useTranslation();
  const trigger = useRef<HTMLButtonElement>(null);
  return <Menu.Root>
    <Menu.Trigger ref={trigger} autoFocus={restore} aria-label={t("identityGroups.options", { name: item.name })}>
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
              <td>{item.source.displayName}</td>
              <td>{item.candidateTargets.map(target => target.name).join(", ")}</td>
              <td><Status item={item} /></td>
              <td><Options item={item} open={view => open(view, ruleId, true)} act={act} restore={fromMenu && focus === ruleId} /></td>
            </tr>;
          })}</tbody>
        </table>
      </div>}
  </>;
}

function Detail({ context, detail, open, act, back, refresh, test, exclude, restoreEdit }: Omit<Choices, "item"> & {
  context: Context; detail: RuleDetails; back: () => void; refresh: () => void; test: boolean; exclude?: Exclusion; restoreEdit: boolean;
}) {
  const { t } = useTranslation();
  const { summary, candidate, published } = detail;
  const { ruleId, retained, availableActions } = summary;
  const [load, setLoad] = useState(false);
  const members = useMembers(context, load);
  const target = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (test) target.current?.querySelector<HTMLElement>("input,button")?.focus();
  }, [test]);
  return <div className="igStack">
    <div><button type="button" onClick={back}><ChevronLeft aria-hidden="true" />{t("identityGroups.title")}</button></div>
    <h2>{summary.name}</h2>
    <Status item={summary} />
    <Expiry retention={retained} />
    <RuleComparison detail={detail} rule={candidate} previous={published} members={members.data} />
    {exclude && availableActions.includes("deactivate") && <p>{t("identityGroups.excludeNext", { name: exclude.label })}</p>}
    <div className="igInline">
      {availableActions.includes("edit") &&
        <button type="button" autoFocus={restoreEdit} onClick={() => open("edit")}>{t("identityGroups.edit")}</button>}
      {actions(summary).map(action => <button key={action.intent} type="button" className={action.intent === "activate" ? "shPrimaryButton" : ""}
        onClick={() => act(action)}>{t("identityGroups." + action.intent)}</button>)}
    </div>
    <ErrorNotice error={members.error} retry={members.reload} />
    {availableActions.includes("test") && <div ref={target}>
      <RuleTest context={context} detail={detail} ruleId={ruleId} rule={candidate} refresh={refresh}
        members={members.data} loadMembers={() => setLoad(true)} enabled />
    </div>}
  </div>;
}

export default function IdentityGroupRulesPage({ exclusion, clearExclusion, ...props }: Context & {
  exclusion?: Exclusion; clearExclusion: () => void;
}) {
  const { t } = useTranslation();
  const optionsCache = useRef<RuleOptions>(undefined);
  const context = { ...props, optionsCache };
  const [params, navigate] = useSearchParams();
  const [pending, setPending] = useState<{ action: Action; params: URLSearchParams }>();
  const action = pending?.params === params ? pending.action : undefined;
  function setAction(value?: Action) {
    setPending(value && { action: value, params });
  }
  const opener = useRef<HTMLButtonElement | null>(null);
  const [origin, setOrigin] = useState<"list" | "menu" | "detail">("list");
  const [filter, setFilter] = useState(all);
  const [focus, setFocus] = useState("");
  const [message, setMessage] = useState("");
  const ruleId = params.get("ruleId") || undefined;
  const mode = params.get("action");
  const exclude = exclusion && exclusion.ruleId === ruleId ? exclusion : undefined;
  const index = useRuleIndex(context, !ruleId, !action && mode !== "create");
  const create = !ruleId && mode === "create" && !!index.data?.availableActions.includes("create");
  const edit = !!ruleId && mode === "edit";
  const form = useEditorData(context, edit || create, ruleId, index.data?.revision);
  const view = useDetails(context, edit ? undefined : ruleId, !action);
  const detail = form.data?.detail ?? view.data;
  const source = useMemberRules(context, exclude, !action && !edit);
  const loading = index.loading || view.loading || form.loading || source.loading;
  const error = index.error ?? view.error ?? form.error ?? source.error;
  function open(view: string, id?: string, replace = false) {
    if (id || view === "create") {
      setFocus(id ?? "create");
      setMessage("");
    }
    navigate({ tab: "rules", ...(id ? { ruleId: id } : {}), ...(view ? { action: view } : {}) }, { replace });
  }
  useMissing(ruleId ? error : undefined, () => {
    clearExclusion();
    setMessage("changed");
    open("", undefined, true);
  });
  function closeAction() {
    const button = opener.current;
    opener.current = null;
    setAction(undefined);
    // The selected menu item is unmounted before the dialog opens.
    if (button) requestAnimationFrame(() => button.focus({ preventScroll: true }));
  }
  function back() {
    open("");
  }
  function refresh() {
    opener.current = null;
    setAction(undefined);
    index.reload();
    view.reload();
    form.reload();
    source.reload();
  }
  function saved(id: string) {
    clearExclusion();
    setOrigin("list");
    setFilter(all);
    setFocus(id);
    setMessage("saved");
    open("", undefined, true);
    refresh();
  }
  function finished() {
    if (!action) return;
    const { intent } = action;
    if ("ruleId" in action) setFocus(action.ruleId);
    if (intent === "delete") {
      clearExclusion();
      open("", undefined, true);
    } else if (intent === "deactivate" && exclude) {
      setOrigin("detail");
      open("edit", exclude.ruleId, true);
    }
    setMessage(intent + "Done");
    context.onChanged?.();
    refresh();
  }
  const highlighted = index.data?.rules.find(row => row.ruleId === focus);
  const actionId = action && "ruleId" in action ? action.ruleId : undefined;
  const item = detail && detail.summary.ruleId === actionId ? detail?.summary : index.data?.rules.find(row => row.ruleId === actionId);
  const revision = detail?.revision ?? index.data?.revision;
  const selection = source.data?.sources.find(row => row.ruleId === ruleId);
  const blocked = exclude && detail && (source.data?.revision !== detail.revision || !selection ||
    !["available", "deactivateFirst"].includes(selection.exclusionStatus));
  if (loading) return <p role="status">{t("identityGroups.checking")}</p>;
  if (error || blocked) return <div className="ig igStack">
    {ruleId && <div><button type="button" onClick={back}><ChevronLeft aria-hidden="true" />{t("identityGroups.title")}</button></div>}
    <ErrorNotice error={error ?? { message: t(selection?.exclusionStatus === "limitReached"
      ? "identityGroups.exclusionLimit" : "identityGroups.changed") }} retry={refresh} />
  </div>;
  return <div className="ig">
    {message && !form.data?.options && <div role="status" className="igNotice">
      {t("identityGroups." + message)}
      {message === "saved" && highlighted?.availableActions.includes("activate") &&
        <button type="button" onClick={() => setAction({ ruleId: highlighted.ruleId, intent: "activate" })}>
          {t("identityGroups.activate")}
        </button>}
    </div>}
    {form.data?.options ? <RuleEditor key={ruleId ?? "new"} context={context} initial={form.data.options} detail={detail}
      exclude={exclude?.userId} cancel={() => origin === "detail" && ruleId ? open("view", ruleId, true) : back()} saved={saved} />
      : detail ? <Detail key={detail.summary.ruleId} context={context} detail={detail} test={mode === "test"}
        open={view => { setOrigin("detail"); open(view, ruleId); }} restoreEdit={origin === "detail"}
        back={back} refresh={refresh} act={setAction} exclude={exclude} />
        : index.data && <RuleList context={context} index={index.data} filter={filter} change={setFilter} refresh={refresh}
          focus={focus} fromMenu={origin === "menu"} open={(view, id, menu) => {
            setOrigin(menu ? "menu" : "list"); open(view, id);
          }} act={(value, trigger) => { opener.current = trigger ?? null; setAction(value); }} />}
    {action && item && revision && <ActionDialog context={context} action={action} revision={revision} item={item} refresh={refresh}
      name={item.name} onDone={finished} onClose={closeAction} />}
  </div>;
}
