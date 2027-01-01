import { i18n } from "../i18n";
import { t } from "../i18n";
import { useTranslation } from "../i18n";
import { useCallback, useEffect, useState } from "react";
import { Copy, MoreHorizontal, UserPlus } from "lucide-react";
import { Link, Navigate, useNavigate, useRouteLoaderData } from "react-router";
import { ApiError, apiJson, jsonOptions } from "../api";
import { memberLabel } from "../memberLabel";
import { ConfirmDialog } from "../components/ConfirmDialog";
import { WorkspaceDialog } from "../components/WorkspaceDialog";
import { ShellPage } from "../shell/ShellPage";
import { redirectAfterWorkspaceNotFound } from "../workspaceAccess";

const ADMIN_ROLES = new Set(["owner", "admin"]);

const ERROR_MESSAGES = () => ({
  workspace_identity_groups_unavailable: t("workspaceMembersRoute.identityGroupsUnavailable"),
  workspace_member_exists: t("workspaceMembersRoute.thisAccountIsAlreadyAMemberOfThisWorkspace"),
  workspace_member_role_unchanged: t("workspaceMembersRoute.theMemberSRoleHasNotChanged"),
  workspace_member_self_operation_forbidden: t("workspaceMembersRoute.youCannotPerformThisActionOnYourOwnMembership"),
  workspace_member_management_forbidden: t("workspaceMembersRoute.onlyOwnersCanManageAdministrators"),
  workspace_invitation_management_forbidden: t("workspaceMembersRoute.onlyOwnersCanManageAdministratorInvitations"),
  workspace_owner_transfer_target_unverifiable: t("workspaceMembersRoute.transferUnverifiable"),
  workspace_owner_transfer_required: t("workspaceMembersRoute.theOwnerCanOnlyBeChangedThroughAnOwnership"),
  workspace_owner_reauthentication_failed: t("settingsRoute.theCurrentPasswordIsIncorrect"),
  workspace_invitation_not_pending: t("workspaceMembersRoute.theInvitationStatusHasChanged"),
});

function errorText(error) {
  const message = error instanceof Error ? error.message : String(error);
  return ERROR_MESSAGES()[message] || message;
}

function roleLabel(role) {
  return { owner: t("workspaceChooserRoute.owner"), admin: t("invitationActivationRoute.administrator"), member: t("invitationActivationRoute.member") }[role] || role;
}

function formatDate(value) {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : new Intl.DateTimeFormat(i18n.resolvedLanguage, {
    month: "numeric",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  }).format(date);
}

export default function WorkspaceMembersRoute({ embedded = false } = {}) {
  const { t } = useTranslation();
  const { user } = useRouteLoaderData("authenticated");
  const { workspace } = useRouteLoaderData("workspace");
  const navigate = useNavigate();
  const base = `/w/${encodeURIComponent(workspace.id)}`;
  const canManageWorkspace = ADMIN_ROLES.has(workspace.role);
  const [members, setMembers] = useState(null);
  const [invitations, setInvitations] = useState(null);
  const [loading, setLoading] = useState(true);
  const [pageError, setPageError] = useState("");
  const [notice, setNotice] = useState(null);
  const [dialogError, setDialogError] = useState("");
  const [busyKeys, setBusyKeys] = useState(() => new Set());
  const [removeTarget, setRemoveTarget] = useState(null);
  const [transferTarget, setTransferTarget] = useState(null);
  const [transferPassword, setTransferPassword] = useState("");
  const [inviteDialog, setInviteDialog] = useState(null);
  const [reissueTarget, setReissueTarget] = useState(null);
  const [revokeTarget, setRevokeTarget] = useState(null);

  const redirectForLostAccess = useCallback(async () => {
    await redirectAfterWorkspaceNotFound(workspace, navigate);
  }, [navigate, workspace]);

  const load = useCallback(async (quiet = false) => {
    if (!quiet) setLoading(true);
    setPageError("");
    try {
      const [memberResult, invitationResult] = await Promise.all([
        apiJson(`/api/workspaces/${encodeURIComponent(workspace.id)}/members`),
        apiJson(`/api/workspaces/${encodeURIComponent(workspace.id)}/invitations`),
      ]);
      if (!Array.isArray(memberResult.members) || !Array.isArray(invitationResult.invitations)) throw new Error("workspace_members_invalid");
      setMembers(memberResult.members);
      setInvitations(invitationResult.invitations);
    } catch (error) {
      if (error instanceof ApiError && error.message === "workspace_not_found") {
        await redirectForLostAccess();
        return;
      }
      if (quiet) setNotice({ kind: "error", text: t("workspaceMembersRoute.unableToReloadValue", { value1: errorText(error) }) });
      else setPageError(errorText(error));
    } finally {
      if (!quiet) setLoading(false);
    }
  }, [redirectForLostAccess, workspace.id, t]);

  useEffect(() => {
    if (canManageWorkspace) void load();
  }, [canManageWorkspace, load]);

  useEffect(() => {
    if (notice?.kind !== "success") return undefined;
    const timeout = window.setTimeout(() => setNotice(null), 4200);
    return () => window.clearTimeout(timeout);
  }, [notice]);

  function setBusy(key, busy) {
    setBusyKeys((current) => {
      const next = new Set(current);
      if (busy) next.add(key);
      else next.delete(key);
      return next;
    });
  }

  async function handleMutationError(error, showError = (text) => setNotice({ kind: "error", text })) {
    if (error instanceof ApiError && error.message === "workspace_not_found") {
      await redirectForLostAccess();
      return;
    }
    if (error instanceof ApiError && [404, 409].includes(error.status)) {
      await load(true);
      showError(t("workspaceMembersRoute.theStatusChangedAndHasBeenReloadedValue", { value1: errorText(error) }));
      return;
    }
    showError(errorText(error));
  }

  async function updateRole(member, role) {
    const key = `member:${member.membershipId}`;
    setBusy(key, true);
    try {
      const result = await apiJson(
        `/api/workspaces/${encodeURIComponent(workspace.id)}/members/${encodeURIComponent(member.membershipId)}`,
        jsonOptions("PATCH", { role }),
      );
      const updated = result.member;
      setMembers((items) => items.map((item) => item.membershipId === updated.membershipId ? { ...item, ...updated } : item));
      setNotice({ kind: "success", text: t("workspaceMembersRoute.valueIsNowValue", { value1: memberLabel(updated), value2: roleLabel(updated.role) }) });
    } catch (error) {
      await handleMutationError(error);
    } finally {
      setBusy(key, false);
    }
  }

  async function updateIdentityGroups(member) {
    const key = `member:${member.membershipId}`;
    const identityGroupsPaused = !member.identityGroupsPaused;
    setNotice(null);
    setBusy(key, true);
    try {
      const result = await apiJson(
        `/api/workspaces/${encodeURIComponent(workspace.id)}/members/${encodeURIComponent(member.membershipId)}/identity-groups`,
        jsonOptions("PATCH", { identityGroupsPaused }),
      );
      if (result.identityGroupsPaused !== identityGroupsPaused) throw new Error();
      setMembers((items) => items.map((item) => item.membershipId === member.membershipId ? { ...item, identityGroupsPaused } : item));
    } catch (error) {
      if (error instanceof ApiError && [403, 404, 409].includes(error.status)) await handleMutationError(error);
      else setNotice({ kind: "error", text: t("workspaceMembersRoute.identityGroupsFailed") });
    } finally {
      setBusy(key, false);
    }
  }

  async function removeMember() {
    if (!removeTarget) return;
    const target = removeTarget;
    const key = `remove:${target.membershipId}`;
    setDialogError("");
    setBusy(key, true);
    try {
      const result = await apiJson(
        `/api/workspaces/${encodeURIComponent(workspace.id)}/members/${encodeURIComponent(target.membershipId)}`,
        { method: "DELETE" },
      );
      if (result.ok !== true) throw new Error("workspace_member_remove_result_invalid");
      setMembers((items) => items.filter((item) => item.membershipId !== target.membershipId));
      setRemoveTarget(null);
      setNotice({ kind: "success", text: t("workspaceMembersRoute.valueWasRemovedFromTheWorkspace", { value1: memberLabel(target) }) });
    } catch (error) {
      await handleMutationError(error, setDialogError);
    } finally {
      setBusy(key, false);
    }
  }

  async function transferOwnership(event) {
    event.preventDefault();
    if (!transferTarget || !transferPassword) return;
    const target = transferTarget;
    const key = `transfer:${target.membershipId}`;
    setDialogError("");
    setBusy(key, true);
    try {
      const result = await apiJson(
        `/api/workspaces/${encodeURIComponent(workspace.id)}/owner-transfer`,
        jsonOptions("POST", {
          targetMembershipId: target.membershipId,
          currentPassword: transferPassword,
        }),
      );
      const owner = result.owner;
      const previousOwner = result.previousOwner;
      setMembers((items) => items.map((item) => {
        if (item.membershipId === owner.membershipId) return owner;
        if (item.membershipId === previousOwner.membershipId) return previousOwner;
        return item;
      }));
      setTransferTarget(null);
      setTransferPassword("");
      setNotice({ kind: "success", text: t("workspaceMembersRoute.ownershipTransferredToValue", { value1: memberLabel(owner) }) });
    } catch (error) {
      await handleMutationError(error, setDialogError);
    } finally {
      setBusy(key, false);
    }
  }

  async function issueInvitation(email, role) {
    setDialogError("");
    setBusy("invite", true);
    try {
      const result = await apiJson(
        `/api/workspaces/${encodeURIComponent(workspace.id)}/invitations`,
        jsonOptions("POST", { email: email.trim(), role }),
      );
      const invitation = result.invitation;
      if (typeof result.inviteUrl !== "string" || !result.inviteUrl) throw new Error("workspace_invite_url_invalid");
      setInvitations((items) => [...items.filter((item) => item.email !== invitation.email), invitation]);
      setInviteDialog({ email: invitation.email, role: invitation.role, inviteUrl: result.inviteUrl });
      setReissueTarget(null);
    } catch (error) {
      await handleMutationError(error, setDialogError);
    } finally {
      setBusy("invite", false);
    }
  }

  async function revokeInvitation() {
    if (!revokeTarget) return;
    const target = revokeTarget;
    const key = `revoke:${target.id}`;
    setDialogError("");
    setBusy(key, true);
    try {
      const result = await apiJson(
        `/api/workspaces/${encodeURIComponent(workspace.id)}/invitations/${encodeURIComponent(target.id)}`,
        { method: "DELETE" },
      );
      if (result.ok !== true) throw new Error("workspace_invitation_revoke_result_invalid");
      setInvitations((items) => items.filter((item) => item.id !== target.id));
      setRevokeTarget(null);
      setNotice({ kind: "success", text: t("workspaceMembersRoute.theInvitationForValueWasRevoked", { value1: target.email }) });
    } catch (error) {
      await handleMutationError(error, setDialogError);
    } finally {
      setBusy(key, false);
    }
  }

  async function copyInviteUrl() {
    setDialogError("");
    setBusy("copy", true);
    try {
      await navigator.clipboard.writeText(inviteDialog.inviteUrl);
      setNotice({ kind: "success", text: t("workspaceMembersRoute.invitationLinkCopied") });
    } catch (error) {
      setDialogError(t("workspaceMembersRoute.unableToCopyInvitationLinkValue", { value1: errorText(error) }));
    } finally {
      setBusy("copy", false);
    }
  }

  if (!canManageWorkspace) {
    return <Navigate replace to={`${base}/app`} state={{ workspaceNotice: t("settingsRoute.youDoNotHaveAccessToWorkspaceSettings") }} />;
  }

  const actorRole = members?.find((member) => member.userId === String(user.id))?.role || workspace.role;
  const canManageRole = (role) => (actorRole === "owner" && (role === "admin" || role === "member"))
    || (actorRole === "admin" && role === "member");
  const inviteBusy = busyKeys.has("invite");
  const copyBusy = busyKeys.has("copy");
  const transferBusy = transferTarget ? busyKeys.has(`transfer:${transferTarget.membershipId}`) : false;
  const removeBusy = removeTarget ? busyKeys.has(`remove:${removeTarget.membershipId}`) : false;
  const revokeBusy = revokeTarget ? busyKeys.has(`revoke:${revokeTarget.id}`) : false;

  const content = <>
    <div className={`shWorkspaceSettingsPage ${embedded ? "isEmbedded" : ""}`}>
      <header className="shWorkspaceSettingsHeader">
        <div>
          <span>{workspace.name}</span>
          <h1>{t("settingsRoute.membersAndPermissions")}</h1>
        </div>
        <button className="shPrimaryButton" type="button" disabled={loading || Boolean(pageError)} onClick={() => { setDialogError(""); setInviteDialog({ email: "", role: "member", inviteUrl: "" }); }}>
          <UserPlus aria-hidden="true" />{t("workspaceMembersRoute.inviteMember")}</button>
      </header>

      <nav className="shWorkspaceSettingsTabs" aria-label={t("workspaceGroupsRoute.permissionSettings")}>
        <span className="isActive" aria-current="page">{t("workspaceGroupsRoute.membersAndInvitations")}</span>
        <Link to={`${base}/settings/groups`}>{t("settingsRoute.groups")}</Link>
        <Link to={`${base}/settings/groups?tab=rules`}>{t("identityGroups.title")}</Link>
      </nav>

      {notice?.kind === "error" ? <p className="shWorkspaceNotice" role="alert">{notice.text}</p> : null}

      {loading ? <div className="shWorkspaceSettingsState" aria-live="polite">{t("workspaceMembersRoute.loadingMembersAndInvitations")}</div> : null}
      {!loading && pageError ? <div className="shWorkspaceSettingsState isError" role="alert">{t("workspaceMembersRoute.unableToLoadWorkspaceSettings")}{pageError}<button type="button" onClick={() => void load()}>{t("router.reloadPage")}</button></div> : null}

      {!loading && !pageError && members ? <>
        <section className="shWorkspaceSettingsSection">
          <header><h2>{t("members.count", { count: members.length })}</h2></header>
          <div className="settingsPanel settingsListPanel shWorkspaceMemberList">
            {members.map((member) => {
              const label = memberLabel(member);
              const isCurrent = member.userId === String(user.id);
              const canMutate = canManageRole(member.role) && !isCurrent;
              const memberBusy = busyKeys.has(`member:${member.membershipId}`);
              return <div className="shWorkspaceMemberRow" key={member.membershipId}>
                <span className="shWorkspaceMemberAvatar" aria-hidden="true">{label.slice(0, 1).toUpperCase()}</span>
                <span className="shWorkspaceMemberIdentity"><strong>{label}{isCurrent ? t("workspaceMembersRoute.you") : ""}</strong><small>{t("workspaceMembersRoute.joined")}{" "}{formatDate(member.createdAt)}{member.identityGroupsPaused ? <> · {t("workspaceMembersRoute.identityGroupsPaused")}</> : null}</small></span>
                {canMutate && actorRole === "owner" ? <select value={member.role} disabled={memberBusy} aria-label={t("workspaceMembersRoute.roleForValue", { value1: label })} onChange={(event) => void updateRole(member, event.target.value)}>
                  <option value="admin">{t("invitationActivationRoute.administrator")}</option><option value="member">{t("invitationActivationRoute.member")}</option>
                </select> : <span className="shWorkspaceRoleLabel">{roleLabel(member.role)}</span>}
                {canMutate && !memberBusy ? <details className="shWorkspaceRowMenu">
                  <summary role="button" aria-label={t("workspaceMembersRoute.memberActionsForValue", { value1: label })}><MoreHorizontal aria-hidden="true" /></summary>
                  <div>
                    {typeof member.identityGroupsPaused === "boolean" ? <button type="button" onClick={() => void updateIdentityGroups(member)}>
                      {member.identityGroupsPaused ? t("workspaceMembersRoute.resumeIdentityGroups") : t("workspaceMembersRoute.pauseIdentityGroups")}
                    </button> : null}
                    {actorRole === "owner" ? <button type="button" onClick={(event) => { event.currentTarget.closest("details").removeAttribute("open"); setDialogError(""); setTransferPassword(""); setTransferTarget(member); }}>{t("workspaceMembersRoute.transferOwnership")}</button> : null}
                    <button type="button" onClick={(event) => { event.currentTarget.closest("details").removeAttribute("open"); setDialogError(""); setRemoveTarget(member); }}>{t("workspaceMembersRoute.removeMember")}</button>
                  </div>
                </details> : <span />}
              </div>;
            })}
          </div>
        </section>

        <section className="shWorkspaceSettingsSection">
          <header><div><h2>{t("workspaceMembersRoute.pendingInvitations")}</h2><p>{t("workspaceMembersRoute.invitationLinksAreShownOnlyWhenIssuedYouCan")}</p></div></header>
          {invitations.length ? <div className="settingsPanel settingsListPanel shWorkspaceInvitationList">
            {invitations.map((invitation) => <div className="shWorkspaceInvitationRow" key={invitation.id}>
              <span className="shWorkspaceMemberIdentity"><strong>{invitation.email}</strong><small>{t("workspaceMembersRoute.created")}{" "}{formatDate(invitation.createdAt)}</small></span>
              <span>{roleLabel(invitation.role)}</span>
              <small>{formatDate(invitation.expiresAt)}{" "}{t("workspaceMembersRoute.expires")}</small>
              {canManageRole(invitation.role) ? <span className="shWorkspaceInvitationActions">
                <button type="button" onClick={() => { setDialogError(""); setReissueTarget(invitation); }}>{t("workspaceMembersRoute.reissue")}</button>
                <button type="button" onClick={() => { setDialogError(""); setRevokeTarget(invitation); }}>{t("workspaceMembersRoute.revoke")}</button>
              </span> : <span />}
            </div>)}
          </div> : null}
        </section>
      </> : null}
    </div>

    {notice?.kind === "success" ? <div className="shWorkspaceToast" role="status">{notice.text}</div> : null}

    {inviteDialog ? <WorkspaceDialog
      title={inviteDialog.inviteUrl ? t("workspaceMembersRoute.invitationLinkCreated") : t("workspaceMembersRoute.inviteMember")}
      description={inviteDialog.inviteUrl ? t("workspaceMembersRoute.thisLinkIsShownOnlyAfterThisIssuance") : t("workspaceMembersRoute.createAnInvitationLinkValidFor72HoursYou")}
      busy={inviteBusy || copyBusy}
      error={dialogError}
      onClose={() => !inviteBusy && !copyBusy && setInviteDialog(null)}
    >
      {inviteDialog.inviteUrl ? <div className="shWorkspaceInviteResult">
        <strong>{inviteDialog.email}</strong>
        <code>{inviteDialog.inviteUrl}</code>
        <p>{t("workspaceMembersRoute.previousUnacceptedInvitationsForThisEmailAreNowInvalid")}</p>
        <footer><button type="button" disabled={copyBusy} onClick={() => setInviteDialog(null)}>{t("workspaceMembersRoute.done")}</button><button className="isPrimary" type="button" disabled={copyBusy} onClick={() => void copyInviteUrl()}><Copy aria-hidden="true" />{t("workspaceMembersRoute.copyLink")}</button></footer>
      </div> : <form onSubmit={(event) => { event.preventDefault(); void issueInvitation(inviteDialog.email, inviteDialog.role); }}>
        <label>{t("loginForm.email")}<input autoFocus type="email" required disabled={inviteBusy} value={inviteDialog.email} onChange={(event) => { setDialogError(""); setInviteDialog({ ...inviteDialog, email: event.target.value }); }} /></label>
        <div className="selectField">{t("invitationActivationRoute.role")}<select aria-label={t("invitationActivationRoute.role")} disabled={inviteBusy} value={inviteDialog.role} onChange={(event) => { setDialogError(""); setInviteDialog({ ...inviteDialog, role: event.target.value }); }}><option value="member">{t("invitationActivationRoute.member")}</option>{actorRole === "owner" ? <option value="admin">{t("invitationActivationRoute.administrator")}</option> : null}</select></div>
        <footer><button type="button" disabled={inviteBusy} onClick={() => setInviteDialog(null)}>{t("agentRunRow.cancel")}</button><button className="isPrimary" type="submit" disabled={inviteBusy || !inviteDialog.email.trim()}>{inviteBusy ? t("workspaceMembersRoute.creating") : t("workspaceMembersRoute.createInvitationLink")}</button></footer>
      </form>}
    </WorkspaceDialog> : null}

    {transferTarget ? <WorkspaceDialog title={t("workspaceMembersRoute.transferWorkspaceOwnership")} description={t("workspaceMembersRoute.transferValueToValueYouWillBecomeAnAdministrator", { value1: workspace.name, value2: memberLabel(transferTarget) })} error={dialogError} busy={transferBusy} onClose={() => { setTransferTarget(null); setTransferPassword(""); }}>
      <form onSubmit={transferOwnership}>
        <label>{t("settingsRoute.currentPassword")}<input autoFocus type="password" autoComplete="current-password" required disabled={transferBusy} value={transferPassword} onChange={(event) => { setDialogError(""); setTransferPassword(event.target.value); }} /></label>
        <footer><button type="button" disabled={transferBusy} onClick={() => { setTransferTarget(null); setTransferPassword(""); }}>{t("agentRunRow.cancel")}</button><button className="isPrimary" type="submit" disabled={transferBusy || !transferPassword}>{transferBusy ? t("workspaceMembersRoute.transferring") : t("workspaceMembersRoute.confirmTransfer")}</button></footer>
      </form>
    </WorkspaceDialog> : null}

    <ConfirmDialog open={Boolean(removeTarget)} title={t("workspaceMembersRoute.removeMemberTitle", { email: removeTarget && memberLabel(removeTarget) })} message={t("workspaceMembersRoute.removeMemberHint")} error={dialogError} busy={removeBusy} onCancel={() => setRemoveTarget(null)} onConfirm={() => void removeMember()} />
    <ConfirmDialog open={Boolean(reissueTarget)} title={t("workspaceMembersRoute.reissueInvitation", { email: reissueTarget?.email })} message={t("workspaceMembersRoute.reissueHint")} error={dialogError} busy={inviteBusy} onCancel={() => setReissueTarget(null)} onConfirm={() => void issueInvitation(reissueTarget.email, reissueTarget.role)} />
    <ConfirmDialog open={Boolean(revokeTarget)} title={t("workspaceMembersRoute.revokeInvitation", { email: revokeTarget?.email })} message={t("workspaceMembersRoute.revokeHint")} error={dialogError} busy={revokeBusy} onCancel={() => setRevokeTarget(null)} onConfirm={() => void revokeInvitation()} />
  </>;
  return embedded ? content : <ShellPage>{content}</ShellPage>;
}
