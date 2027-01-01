"""Live custom group assignments for chat selection, policy validation and dispatch."""
from .identity_groups import active_group_matches
from .models import WORKSPACE_ROLES, WorkspaceGroup, WorkspaceMembership


def active_members(workspace_id):
    return WorkspaceMembership.objects.filter(
        workspace_id=workspace_id, workspace__status="active", user__is_active=True, role__in=WORKSPACE_ROLES,
    )


def _assignments(workspace_id, members, *, issued_at=None, at=None):
    # A managed group can only grant access through a current identity match.
    manual = WorkspaceGroup.members.through.objects.filter(
        workspacegroup__workspace_id=workspace_id, workspacegroup__kind="custom",
        workspacegroup__identity_group__isnull=True, workspacemembership__in=members,
    )
    automatic = active_group_matches(workspace_id, issued_at=issued_at, at=at).filter(verification__membership__in=members)
    return manual, automatic


def effective_group_ids(workspace_id, members, *, issued_at=None, at=None):
    manual, automatic = _assignments(workspace_id, members, issued_at=issued_at, at=at)
    return manual.values_list("workspacegroup_id", flat=True).union(
        automatic.values_list("rule__target_id", flat=True)
    )


def group_assignments(workspace_id, members, group_ids):
    manual, automatic = _assignments(workspace_id, members)
    direct = manual.filter(workspacegroup_id__in=group_ids)
    matches = automatic.filter(rule__target_id__in=group_ids)
    return direct.values_list("workspacemembership_id", "workspacegroup_id").union(
        matches.values_list("verification__membership_id", "rule__target_id")
    )
