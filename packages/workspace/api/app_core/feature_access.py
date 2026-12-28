"""Workspace capabilities complement the resource checks for each operation."""
from typing import Literal, get_args

from django.db.models import Q

from .effective_groups import active_members, effective_group_ids
from .models import WorkspaceFeaturePolicy, WorkspaceMembership
from .workspace_access import WORKSPACE_ADMIN_ROLES


WorkspaceNavigationItem = Literal[
    "inbox", "myIssues", "reviews", "agent", "library", "extensions", "favorites",
    "teamHome", "teamIssues", "teamProjects", "teamViews", "teamLoops",
]
ITEMS = get_args(WorkspaceNavigationItem)
DEFAULT_NAVIGATION = ("agent", "library", "favorites")


def initial_items(workspace):
    menu = workspace.navigation_items
    return list(DEFAULT_NAVIGATION) if menu is None else list(dict.fromkeys(["agent", *menu]))


def _effective_items(membership: WorkspaceMembership) -> list[str] | None:
    """Explicit custom selections replace the baseline and intersect each other."""
    workspace_id = membership.workspace_id
    policies = WorkspaceFeaturePolicy.objects.filter(group__workspace_id=workspace_id, items__isnull=False)
    baseline = Q(group__kind="all_members")
    if membership.role in WORKSPACE_ADMIN_ROLES:
        return policies.filter(baseline).values_list("items", flat=True).first()

    members = active_members(workspace_id).filter(pk=membership.pk, user_id=membership.user_id)
    groups = effective_group_ids(workspace_id, members)
    rows = policies.filter(baseline | Q(group_id__in=groups)).values_list("group__kind", "items")
    default = None
    selected = None
    for kind, items in rows:
        if kind == "all_members":
            default = items
        elif selected is None:
            selected = set(items)
        else:
            selected.intersection_update(items)
    if selected is None:
        return default
    return [key for key in ITEMS if key in selected]


def workspace_features(membership: WorkspaceMembership):
    items = _effective_items(membership)
    # Menu visibility on its own never grants access or limits administrators.
    return {
        "navigationItems": membership.workspace.navigation_items if items is None else items,
        "featureItems": None if membership.role in WORKSPACE_ADMIN_ROLES else items,
    }


def feature_allowed(membership: WorkspaceMembership | None, key: str) -> bool:
    """Call with a freshly authorized membership, including on writes."""
    if membership is None or membership.suspended_at is not None or key not in (*ITEMS, "issues"):
        return False
    if membership.role in WORKSPACE_ADMIN_ROLES:
        return True
    items = _effective_items(membership)
    if items is None:
        return True
    if key == "issues":
        return "myIssues" in items or "teamIssues" in items
    return key in items
