import { ChevronRight, Plus, TriangleAlert } from "lucide-react";
import { useState } from "react";
import { useLocation, useNavigate } from "react-router";
import { WorkspaceDialog } from "../components/WorkspaceDialog";
import { useTranslation } from "../i18n";
import { ActionDialog } from "./IdentityGroupActions";
import { type Context, useGroupRules, useMemberRules, useMissing } from "./IdentityGroupApi";
import { exclusiveSet } from "./IdentityGroupContract";
import type { Action, GroupRules, Member } from "./IdentityGroupRules";
import { ErrorNotice, Expiry } from "./IdentityGroupViews";

type Link = GroupRules["links"][number];
type Deleted = Extract<Link, { kind: "deletedRetention" }>;
type Props = Context & {
  groupId: string;
  members?: Member[];
  sources: Map<string, number>;
  covered: boolean;
  onMissing: () => void;
  openRule: (ruleId?: string, member?: Member, returnLabel?: string) => void;
};

function State({ state }: { state: string }) {
  const { t } = useTranslation();
  return <span className="igLinkedState" data-state={state}>{t("identityGroups." + state)}</span>;
}

function MemberSources({ context, member, close, choose }: {
  context: Props; member: Member; close: () => void; choose: (ruleId: string) => void;
}) {
  const { t, i18n } = useTranslation();
  const result = useMemberRules(context, { ...member, groupId: context.groupId });
  useMissing(result.error, context.onMissing);
  return <WorkspaceDialog title={t("identityGroups.memberSources", { name: member.ruleLabel })} onClose={close} className="igDialog">
    <div className="igLinkedRows">
      <ErrorNotice error={result.error} retry={result.reload} />
      {result.loading && <span role="status">{t("identityGroups.checking")}</span>}
      {result.data?.sources.map(row => (
        <button key={row.ruleId} type="button" onClick={() => choose(row.ruleId)}>
          <span>{row.name}
            <small>{row.source.displayName}
              {row.state !== "active" && <time dateTime={row.expiresAt}>{t("identityGroups.retainedUntil", {
                time: new Date(row.expiresAt).toLocaleString(i18n.language, { dateStyle: "medium", timeStyle: "short" }),
              })}</time>}
            </small>
          </span>
          <State state={row.state} /><ChevronRight aria-hidden="true" />
        </button>
      ))}
      {result.data && !result.data.sources.length && <p>{t("identityGroups.noContributor")}</p>}
    </div>
  </WorkspaceDialog>;
}

function Related({ data, open, change }: {
  data: GroupRules; open: (id?: string) => void; change: (action: Action) => void;
}) {
  const { t } = useTranslation();
  const { group, links, availableActions } = data;
  const [value, setValue] = useState<string>();
  const current = value ?? group.exclusiveSet;
  return <div className="igRelated">
    {availableActions.includes("create") &&
      <button type="button" className="igAddLinked" onClick={() => open()}>
        <Plus aria-hidden="true" />{t("identityGroups.addLinked")}
      </button>}
    {data.blockedActions.map(row => <p key={row.action}>{t("identityGroups." + row.reason)}</p>)}
    {links.length ? <div className="igLinkedRows settingsPanel settingsListPanel">
      {links.map(link => {
        if (link.kind === "deletedRetention") return (
          <button key={link.ruleId} type="button" onClick={() => open(link.ruleId)}>
            <span>{link.name}<small>{t("identityGroups.retained", { total: link.retained.count })}</small></span>
            <State state={link.kind} /><ChevronRight aria-hidden="true" />
          </button>
        );
        const { summary, relations, retained } = link;
        const pending = !relations.includes("publishedTarget");
        return <button key={summary.ruleId} type="button" onClick={() => open(summary.ruleId)}>
          <span>{pending ? summary.name : summary.publishedName ?? summary.name}
            {retained.count > 0 && summary.state !== "active" &&
              <small>{t("identityGroups.retained", { total: retained.count })}</small>}
            {!pending && summary.publication === "changed" && relations.includes("candidateTarget") &&
              <small>{t("identityGroups.changes")}</small>}
          </span>
          <State state={pending ? "pendingPublication" : summary.state} /><ChevronRight aria-hidden="true" />
        </button>;
      })}
    </div> : <p>{t("identityGroups.noLinked")}</p>}
    {availableActions.includes("changeExclusiveSet") && <div className="ig igInline igExclusive">
      <label>{t("identityGroups.exclusive")}
        <input placeholder={t("identityGroups.optional")} value={current}
          onChange={event => setValue([...event.target.value].slice(0, 64).join(""))} />
      </label>
      <button type="button" disabled={group.exclusiveSet === current.trim() || !exclusiveSet.safeParse(current).success}
        onClick={() => change({ intent: "changeExclusiveSet", groupId: group.id, exclusiveSet: current.trim() })}>
        {t("identityGroups.changeExclusiveSet")}
      </button>
    </div>}
  </div>;
}

export default function IdentityManagedGroup(context: Props) {
  const { t } = useTranslation();
  const { members, groupId, onMissing, openRule, covered } = context;
  const navigate = useNavigate();
  const location = useLocation();
  const [selected, setSelected] = useState<string>();
  const [deleted, setDeleted] = useState<Deleted>();
  const [action, setAction] = useState<Action>();
  const result = useGroupRules(context, groupId, !action && !covered);
  useMissing(result.error, onMissing);
  const data = result.data;
  const panel: string | undefined = covered ? undefined : location.state?.groupPanel;
  const person = members?.find(row => row.membershipId === selected);
  function show(kind: "sources" | "conflicts") {
    navigate({ search: location.search }, { state: { groupPanel: kind }, preventScrollReset: true });
  }
  function close() { navigate(-1); }
  function open(id?: string) {
    const link = data?.links.find(row => row.kind === "deletedRetention" && row.ruleId === id);
    if (link?.kind === "deletedRetention") {
      setDeleted(link);
      return;
    }
    openRule(id, panel === "sources" ? person : undefined, t(panel === "sources" ? "identityGroups.returnSources"
      : panel === "conflicts" ? "identityGroups.returnConflicts" : "identityGroups.returnRelated"));
  }
  function refresh() {
    setAction(undefined);
    setDeleted(undefined);
    result.reload();
  }

  return <>
    {members && (members.length ? <div className="igLinkedRows settingsPanel settingsListPanel">
      {members.map(member => {
        const count = context.sources.get(member.membershipId);
        return <button key={member.membershipId} type="button" onClick={() => { setSelected(member.membershipId); show("sources"); }}>
          <span className="shWorkspaceMemberAvatar" aria-hidden="true">{[...member.ruleLabel][0]?.toUpperCase()}</span>
          <span>{member.ruleLabel}</span>
          <span className="igSourceCount">{count ? t("identityGroups.sourceCount", { count }) : t("identityGroups.viewSources")}</span>
          <ChevronRight aria-hidden="true" />
        </button>;
      })}
    </div> : <p className="igEmpty" role="status">{t("identityGroups.noEffectiveMembers")}</p>)}
    <ErrorNotice error={result.error} retry={result.reload} />
    {!members && result.loading && <p role="status">{t("identityGroups.checking")}</p>}
    {data && (members ? data.conflictCount > 0 &&
      <button type="button" className="igConflictLink" onClick={() => show("conflicts")}>
        <TriangleAlert aria-hidden="true" />{t("identityGroups.conflictCount", { count: data.conflictCount })}
        <ChevronRight aria-hidden="true" />
      </button> : <Related key={data.revision} data={data} open={open} change={setAction} />)}
    {!action && !deleted && panel === "sources" && person &&
      <MemberSources context={context} member={person} close={close} choose={open} />}
    {!action && !deleted && panel === "conflicts" && data && data.conflictCount > 0 &&
      <WorkspaceDialog title={t("identityGroups.groupConflict")} onClose={close} className="igDialog">
        <p>{t("identityGroups.conflictExplanation", { count: data.conflictCount })}</p>
        <div className="igLinkedRows">
          {data.conflicts.flatMap(({ group, rules }) => rules.map(rule => (
            <button key={group.id + ":" + rule.ruleId} type="button" onClick={() => open(rule.ruleId)}>
              <span>{group.name}<small>{rule.name}</small></span><ChevronRight aria-hidden="true" />
            </button>
          )))}
        </div>
      </WorkspaceDialog>}
    {!covered && deleted && !action && <WorkspaceDialog title={deleted.name} onClose={() => setDeleted(undefined)} className="igDialog">
      <div className="ig igStack">
        <State state={deleted.kind} />
        <span>{t("identityGroups.retained", { total: deleted.retained.count })}</span>
        <Expiry retention={deleted.retained} />
      </div>
      <footer>{deleted.availableActions.includes("revoke") && <button type="button"
        onClick={() => setAction({ intent: "revoke", ruleId: deleted.ruleId })}>{t("identityGroups.previewRevoke")}</button>}</footer>
    </WorkspaceDialog>}
    {!covered && action && data && <ActionDialog context={context} revision={data.revision} group={data.group} action={action}
      name={deleted?.name ?? data.group.name} refresh={refresh} onClose={() => setAction(undefined)}
      onDone={() => { refresh(); context.onChanged?.(); }} />}
  </>;
}
