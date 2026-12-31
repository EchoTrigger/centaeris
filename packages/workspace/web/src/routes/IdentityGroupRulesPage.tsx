import { Menu } from "@centaeris/ui/primitives/menu";
import { ChevronLeft, Ellipsis, Plus } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { useSearchParams } from "react-router";
import { useTranslation } from "../i18n";
import { ActionDialog, actions } from "./IdentityGroupActions";
import { type Context, base, useRequest } from "./IdentityGroupApi";
import { RuleEditor } from "./IdentityGroupEditor";
import { type Action, type Catalog, type Item, canExclude, catalogSchema, detailSchema, groupName, memberSchema } from "./IdentityGroupRules";
import { RuleTest } from "./IdentityGroupTest";
import { ErrorNotice, RuleComparison, Status, conditionText } from "./IdentityGroupViews";
import "./IdentityGroups.css";

type Exclusion = { ruleId: string; userId: string; label: string };
type Filter = { query: string; state: string; source: string };
type Choices = { item: Item; open: (view: string) => void; act: (value: Action, opener?: HTMLButtonElement | null) => void };
const all: Filter = { query: "", state: "", source: "" };

function Options({ item, open, act, restore }: Choices & { restore: boolean }) {
  const { t } = useTranslation();
  const trigger = useRef<HTMLButtonElement>(null);
  return <Menu.Root>
    <Menu.Trigger ref={trigger} autoFocus={restore} aria-label={t("identityGroups.options", { name: item.rule.name })}>
      <Ellipsis aria-hidden="true" />
    </Menu.Trigger>
    <Menu.Portal>
      <Menu.Positioner className="catalogMenuPositioner" side="bottom" align="end" sideOffset={6}>
        <Menu.Popup className="catalogMenu libraryCreateMenu">
          <Menu.Item className="catalogMenuItem" onClick={() => open("view")}>{t("identityGroups.view")}</Menu.Item>
          {item.sourceAvailable && <Menu.Item className="catalogMenuItem" onClick={() => open("test")}>{t("identityGroups.test")}</Menu.Item>}
          {item.state === "inactive" && <Menu.Item className="catalogMenuItem" onClick={() => open("edit")}>{t("identityGroups.edit")}</Menu.Item>}
          {actions(item).map(action => <Menu.Item className="catalogMenuItem" key={action.intent}
            onClick={() => act(action, trigger.current)}>{t("identityGroups." + action.intent)}</Menu.Item>)}
        </Menu.Popup>
      </Menu.Positioner>
    </Menu.Portal>
  </Menu.Root>;
}

function RuleList({ catalog, filter, change, open, act, focus, fromMenu }: {
  catalog: Catalog; filter: Filter; change: (state: Filter) => void;
  open: (view: string, ruleId?: string, menu?: boolean) => void; act: Choices["act"]; focus: string; fromMenu: boolean;
}) {
  const { t } = useTranslation();
  const providerNames = new Map(catalog.providers.map(source => [source.id, source.displayName]));
  for (const { rule } of catalog.rules) {
    if (!providerNames.has(rule.providerId)) providerNames.set(rule.providerId, rule.providerId);
  }
  const visible = catalog.rules.filter(item => {
    const { rule } = item;
    return (!filter.state || item.state === filter.state) && (!filter.source || rule.providerId === filter.source)
      && [rule.name, conditionText(catalog, rule), ...rule.targets.map(target => groupName(catalog, target.groupId))]
        .some(text => text.toLocaleLowerCase().includes(filter.query.trim().toLocaleLowerCase()));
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
      <button ref={focus === "create" ? initial : undefined} type="button" className="shPrimaryButton" onClick={() => open("create")}>
        <Plus aria-hidden="true" />{t("identityGroups.addRule")}
      </button>
    </div>
    {!visible.length ? <p className="igEmpty">{t(catalog.rules.length ? "identityGroups.noResults" : "identityGroups.empty")}</p>
      : <div className="igTable">
        <table className="igList">
          <thead><tr>{["name", "sourceCondition", "assign", "state", "actions"].map(key =>
            <th scope="col" key={key}>{t("identityGroups." + key)}</th>)}</tr></thead>
          <tbody>{visible.map(item => {
            const { ruleId, rule } = item;
            return <tr key={ruleId}>
              <th scope="row">
                <button type="button" ref={!fromMenu && focus === ruleId ? initial : undefined} className="igName" onClick={() => open("view", ruleId)}>
                  {rule.name}
                </button>
              </th>
              <td>{providerNames.get(rule.providerId)}<small>{conditionText(catalog, rule)}</small></td>
              <td>{rule.targets.map(target => groupName(catalog, target.groupId)).join(", ")}</td>
              <td><Status item={item} /></td>
              <td><Options item={item} open={view => open(view, ruleId, true)} act={act} restore={fromMenu && focus === ruleId} /></td>
            </tr>;
          })}</tbody>
        </table>
      </div>}
  </>;
}

function Detail({ context, catalog, item, open, act, back, refresh, test, exclude, restoreEdit }: Choices & {
  context: Context; catalog: Catalog; back: () => void; refresh: () => void; test: boolean; exclude?: Exclusion; restoreEdit: boolean;
}) {
  const { t } = useTranslation();
  const { ruleId, rule, retained } = item;
  const [load, setLoad] = useState(rule.excludedUserIds.length > 0);
  const detail = useRequest(base(context.workspaceId) + "/rules/" + ruleId, detailSchema, context.onLostAccess);
  const excluded = detail.data?.published?.excludedUserIds;
  const members = useRequest(load || excluded?.length ? "/api/workspaces/" + encodeURIComponent(context.workspaceId) + "/members" : null,
    memberSchema, context.onLostAccess);
  const target = useRef<HTMLDivElement>(null);
  const stale = detail.data && (detail.data.revision !== catalog.revision || detail.data.item.ruleId !== ruleId);
  useEffect(() => {
    if (test && detail.data && !stale) target.current?.querySelector<HTMLElement>("input,button")?.focus();
  }, [test, detail.data, stale]);

  return <div className="igStack">
    <div><button type="button" onClick={back}><ChevronLeft aria-hidden="true" />{t("identityGroups.title")}</button></div>
    <h2>{rule.name}</h2>
    <Status item={item} />
    {retained.earliest && retained.latest && <p>{t("identityGroups.expiry", {
      start: new Date(retained.earliest).toLocaleString(), end: new Date(retained.latest).toLocaleString(),
    })}</p>}
    {detail.loading && t("identityGroups.checking")}
    <ErrorNotice error={stale ? { message: t("identityGroups.changed") } : detail.error} retry={refresh} />
    {detail.data && !stale && <>
      <RuleComparison catalog={catalog} rule={rule} previous={detail.data.published} members={members.data?.members} />
      {exclude && <p>{t("identityGroups.excludeNext", { name: exclude.label })}</p>}
      <div className="igInline">
        {item.state === "inactive" && <button type="button" autoFocus={restoreEdit} onClick={() => open("edit")}>{t("identityGroups.edit")}</button>}
        {actions(item).map(action => <button key={action.intent} type="button" className={action.intent === "activate" ? "shPrimaryButton" : ""}
          onClick={() => act(action)}>{t("identityGroups." + action.intent)}</button>)}
      </div>
      <ErrorNotice error={members.error} retry={members.reload} />
      {item.sourceAvailable && <div ref={target}>
        <RuleTest context={context} catalog={catalog} ruleId={ruleId} rule={rule}
          members={members.data?.members} loadMembers={() => setLoad(true)} enabled />
      </div>}
    </>}
  </div>;
}

export function IdentityGroupRulesPage({ exclusion, clearExclusion, ...context }: Context & {
  exclusion?: Exclusion; clearExclusion: () => void;
}) {
  const { t } = useTranslation();
  const [params, navigate] = useSearchParams();
  const [action, setAction] = useState<Action>();
  const opener = useRef<HTMLButtonElement | null>(null);
  const [origin, setOrigin] = useState<"list" | "menu" | "detail">("list");
  const [filter, setFilter] = useState(all);
  const [focus, setFocus] = useState("");
  const [message, setMessage] = useState("");
  const { data, error, loading, reload } = useRequest(base(context.workspaceId), catalogSchema, context.onLostAccess);
  const ruleId = params.get("ruleId");
  const item = data?.rules.find(row => row.ruleId === ruleId);
  const mode = params.get("action");
  const exclude = exclusion && exclusion.ruleId === ruleId ? exclusion : undefined;
  function open(view: string, id?: string, replace = false) {
    if (id || view === "create") {
      setFocus(id ?? "create");
      setMessage("");
    }
    navigate({ tab: "rules", ...(id ? { ruleId: id } : {}), ...(view ? { action: view } : {}) }, { replace });
  }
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
    reload();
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
  const highlighted = data?.rules.find(row => row.ruleId === focus);
  if (item && exclude && !canExclude(item.rule, exclude.userId)) {
    return <div className="ig igStack">
      <div><button type="button" onClick={back}><ChevronLeft aria-hidden="true" />{t("identityGroups.title")}</button></div>
      <h2>{item.rule.name}</h2>
      <p role="alert">{t("identityGroups.exclusionLimit")}</p>
    </div>;
  }
  const editor = (mode === "create" && !ruleId) || (mode === "edit" && item?.state === "inactive");
  return <div className="ig">
    {loading && <p role="status">{t("identityGroups.checking")}</p>}
    <ErrorNotice error={error} retry={reload} />
    {data && <>
      {message && !editor && <div role="status" className="igNotice">
        {t("identityGroups." + message)}
        {message === "saved" && highlighted?.sourceAvailable && highlighted.state === "inactive" &&
          <button type="button" onClick={() => setAction({ ruleId: highlighted.ruleId, intent: "activate" })}>
            {t("identityGroups.activate")}
          </button>}
      </div>}
      {editor ? <RuleEditor key={item?.ruleId ?? "new"} context={context} initial={data} item={item}
        exclude={exclude?.userId} cancel={() => origin === "detail" && item ? open("view", item.ruleId, true) : back()} saved={saved} />
        : item ? <Detail key={item.ruleId} context={context} catalog={data} item={item} test={mode === "test"}
          open={view => { setOrigin("detail"); open(view, item.ruleId); }} restoreEdit={origin === "detail"}
          back={back} refresh={refresh} act={setAction} exclude={exclude} />
          : ruleId ? <div className="igInline"><p>{t("identityGroups.notFound")}</p>
            <button type="button" onClick={back}>{t("identityGroups.title")}</button></div>
            : <RuleList catalog={data} filter={filter} change={setFilter} focus={focus} fromMenu={origin === "menu"}
              open={(view, id, menu) => { setOrigin(menu ? "menu" : "list"); open(view, id); }}
              act={(value, trigger) => { opener.current = trigger ?? null; setAction(value); }} />}
      {action && <ActionDialog context={context} action={action} catalog={data} refresh={refresh}
        name={data.rules.find(row => "ruleId" in action && row.ruleId === action.ruleId)?.rule.name ?? ""}
        onDone={finished} onClose={closeAction} />}
    </>}
  </div>;
}
