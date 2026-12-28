from collections.abc import Collection

from django.db import connection
from django.db.models import Exists, OuterRef, Q

from app_core.identity_groups import active_group_matches

from app_core.models import (
    SOURCE_ACCESS_LEVELS,
    Source,
    SourceAudience,
    SourceGrant,
    WORKSPACE_ROLES,
    Workspace,
    WorkspaceMembership,
)


WORKSPACE_ADMIN_ROLES = frozenset({"owner", "admin"})
SOURCE_ACCESS_RANK = {"read": 1, "write": 2, "control": 3}


def workspace_membership_for(
    user,
    workspace_id: str,
    *,
    allowed_roles: Collection[str] = WORKSPACE_ROLES,
) -> WorkspaceMembership | None:
    roles = frozenset(allowed_roles)
    if not roles or not roles <= WORKSPACE_ROLES:
        raise ValueError("unsupported workspace role set")
    if not user.is_authenticated:
        return None
    return (
        WorkspaceMembership.objects.select_related("workspace")
        .filter(
            workspace_id=workspace_id,
            workspace__status="active",
            user=user,
            user__is_active=True,
            role__in=roles,
        )
        .first()
    )


def locked_workspace_membership_for(
    user,
    workspace_id: str,
    *,
    allowed_roles: Collection[str] = WORKSPACE_ROLES,
) -> WorkspaceMembership | None:
    roles = frozenset(allowed_roles)
    if not roles or not roles <= WORKSPACE_ROLES:
        raise ValueError("unsupported workspace role set")
    workspace = (
        Workspace.objects.select_for_update()
        .filter(id=workspace_id, status="active")
        .first()
    )
    if workspace is None:
        return None
    return WorkspaceMembership.objects.select_for_update(of=("self",)).filter(
        workspace=workspace,
        user=user,
        user__is_active=True,
        role__in=roles,
    ).first()


def shared_submission_membership_for(user, workspace_id: str) -> WorkspaceMembership | None:
    """Pin public submission authority; callers separately serialize operation IDs.

    Configuration, membership and coordination writers retain Workspace UPDATE,
    which conflicts with this SHARE pin. Do not substitute KEY SHARE: ordinary
    status/role updates must remain excluded through the acceptance commit.
    """
    if not connection.in_atomic_block:
        raise RuntimeError("submission_authorization_requires_transaction")
    if not user.is_authenticated:
        return None
    workspace = next(iter(Workspace.objects.raw(
        "SELECT * FROM app_core_workspace WHERE id=%s AND status='active' FOR SHARE", [workspace_id])), None)
    if workspace is None:
        return None
    membership = next(iter(WorkspaceMembership.objects.raw(
        "SELECT * FROM app_core_workspacemembership WHERE workspace_id=%s AND user_id=%s "
        "AND suspended_at IS NULL AND role IN ('owner','admin','member') "
        "AND EXISTS (SELECT 1 FROM auth_user WHERE id=%s AND is_active) FOR SHARE",
        [workspace_id, user.pk, user.pk])), None)
    if membership is not None:
        membership.workspace = workspace
    return membership


def agent_run_actor_active(agent_run) -> bool | None:
    """None means the original grant is gone. An inactive actor still owns the input history."""
    active = WorkspaceMembership.objects.filter(
        Q(revoked_at__isnull=True) | Q(revoked_at__lt=agent_run.createdAt),
        id=agent_run.membership_ref,
        workspace_id=agent_run.workspace_id,
        workspace__status="active",
        user_id=agent_run.user_id,
        role__in=WORKSPACE_ROLES,
    ).values_list("user__is_active", flat=True).first()
    if active is None or agent_run.session.purpose != "agentRunApi":
        return active
    from .agent_run_api_credentials import authority_is_current, credential_for_run
    credential = credential_for_run(agent_run)
    return active if credential and authority_is_current(credential) else None


def agent_run_membership_is_current(agent_run) -> bool:
    return agent_run_actor_active(agent_run) is True


def _workspace_source_grants(workspace_id, membership_ids, *, issued_at=None):
    matches = active_group_matches(workspace_id, issued_at=issued_at).filter(
        verification__membership_id__in=membership_ids,
    )
    audience = SourceAudience.objects.filter(source_id=OuterRef("source_id"))
    return (
        SourceGrant.objects.filter(
            workspace_id=workspace_id, source__workspace_id=workspace_id, workspaceGroup__workspace_id=workspace_id,
        )
        .filter(
            Q(workspaceGroup__identity_group__isnull=True, workspaceGroup__kind="all_members")
            | Q(workspaceGroup__identity_group__isnull=True, workspaceGroup__members__in=membership_ids)
            | Q(workspaceGroup_id__in=matches.values("rule__target_id"))
        )
        .filter(~Exists(audience) | Exists(audience.filter(group_id=OuterRef("workspaceGroup_id"))))
        .distinct()
    )


def _active_membership(membership):
    return WorkspaceMembership.objects.filter(
        pk=membership.pk, workspace_id=membership.workspace_id, workspace__status="active",
        user_id=membership.user_id, user__is_active=True, role__in=WORKSPACE_ROLES,
    )


def source_grants_for_membership(membership: WorkspaceMembership):
    # Even an all-members grant requires the original membership to still be active.
    return _workspace_source_grants(membership.workspace_id, [membership.pk]).filter(
        Exists(_active_membership(membership))
    )


def readable_sources_for_memberships(workspace_id, memberships, *, issued_at=None):
    memberships = memberships.filter(user__is_active=True)
    if issued_at is not None:
        memberships = memberships.filter(Q(revoked_at__isnull=True) | Q(revoked_at__lt=issued_at))
    grants = _workspace_source_grants(workspace_id, memberships.values("pk"), issued_at=issued_at)
    return Source.objects.filter(workspace_id=workspace_id).filter(
        Exists(memberships),
        Exists(memberships.filter(role__in=WORKSPACE_ADMIN_ROLES)) | Q(pk__in=grants.values("source_id")),
    )


def source_access_map_for_workspace_member(user, workspace_id: str):
    membership = workspace_membership_for(user, workspace_id)
    if membership is None:
        return None
    if membership.role in WORKSPACE_ADMIN_ROLES:
        return {
            source_id: "control"
            for source_id in Source.objects.filter(
                workspace_id=workspace_id
            ).values_list("id", flat=True)
        }
    access_by_source = {}
    for source_id, access_level in source_grants_for_membership(membership).values_list(
        "source_id", "accessLevel"
    ):
        current = access_by_source.get(source_id)
        if current is None or SOURCE_ACCESS_RANK[access_level] > SOURCE_ACCESS_RANK[current]:
            access_by_source[source_id] = access_level
    return access_by_source


def source_access_level_for_membership(membership: WorkspaceMembership, source):
    if membership.workspace_id != source.workspace_id:
        raise ValueError("Source membership workspace mismatch")
    if membership.role in WORKSPACE_ADMIN_ROLES:
        if _active_membership(membership).filter(role__in=WORKSPACE_ADMIN_ROLES).exists():
            return "control"
    grants = source_grants_for_membership(membership).filter(source=source)
    highest = None
    for access_level in grants.values_list("accessLevel", flat=True):
        if highest is None or SOURCE_ACCESS_RANK[access_level] > SOURCE_ACCESS_RANK[highest]:
            highest = access_level
    return highest


def source_access_is_at_least(
    membership: WorkspaceMembership,
    source,
    required_access: str,
) -> bool:
    if required_access not in SOURCE_ACCESS_LEVELS:
        raise ValueError(f"unsupported source access level: {required_access}")
    actual = source_access_level_for_membership(membership, source)
    return actual is not None and SOURCE_ACCESS_RANK[actual] >= SOURCE_ACCESS_RANK[required_access]
