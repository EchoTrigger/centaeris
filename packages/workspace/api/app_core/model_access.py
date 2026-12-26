"""Use the same current membership and model audience for listing and execution."""

from django.db.models import Exists, OuterRef, Q

from .models import (
    WORKSPACE_ROLES,
    WorkspaceGroup,
    WorkspaceMaterialRanking,
    WorkspaceMembership,
    WorkspaceModelAccess,
)
from .workspace_resources import models_for_workspace


def _members(workspace_id, user_id, membership_ref):
    members = WorkspaceMembership.objects.filter(
        workspace_id=workspace_id, workspace__status="active",
        user_id=user_id, user__is_active=True, role__in=WORKSPACE_ROLES,
    )
    return members if membership_ref is None else members.filter(pk=membership_ref)


def _groups(workspace_id, members):
    return WorkspaceGroup.objects.filter(
        workspace_id=workspace_id, kind="custom", members__in=members,
    )


def authorized_models(workspace_id, user_id, *, purpose="chat", membership_ref=None):
    """Check authorization separately from availability for accepted operation receipts."""
    if purpose not in {"chat", "title"}:
        raise ValueError("model_purpose_invalid")
    models = models_for_workspace(workspace_id)
    if workspace_id is None:
        return models.filter(provider__isnull=True)
    members = _members(workspace_id, user_id, membership_ref)
    groups = _groups(workspace_id, members)
    access = WorkspaceModelAccess.objects.filter(
        workspace_id=workspace_id, family_id=OuterRef("familyId"), requires_review=False,
    )
    if purpose == "chat":
        access = access.filter(Q(chat_all_members=True) | Q(chat_groups__in=groups))
    else:
        access = access.filter(Q(title_all_members=True) | Q(title_groups__in=groups))
    return models.filter(Exists(members)).filter(Q(provider__isnull=True) | Exists(access))


def selectable_models(workspace_id, user_id):
    return authorized_models(workspace_id, user_id).filter(
        Q(provider__isnull=True) | Q(provider__enabled=True, provider__archivedAt__isnull=True),
        enabled=True, isCurrent=True,
    )


def run_model_allowed(run, *, receipt=False):
    if not run.membership_ref:
        return False
    query = authorized_models(run.workspace_id, run.user_id, membership_ref=run.membership_ref)
    if not receipt:
        # A frozen diagnostic run has no external provider or credentials.
        query = query.filter(
            Q(provider__isnull=True)
            | Q(enabled=True, isCurrent=True, provider__enabled=True, provider__archivedAt__isnull=True)
        )
    return query.filter(pk=run.modelConfig_id).exists()


def title_model_allowed(run, model):
    return bool(run.membership_ref and model and authorized_models(
        run.workspace_id, run.user_id, purpose="title", membership_ref=run.membership_ref,
    ).filter(pk=model.pk, enabled=True, isCurrent=True, provider__enabled=True,
             provider__archivedAt__isnull=True).exists())


def authorized_rankings(run):
    if not run.membership_ref:
        return WorkspaceMaterialRanking.objects.none()
    members = _members(run.workspace_id, run.user_id, run.membership_ref)
    return WorkspaceMaterialRanking.objects.filter(
        Exists(members), Q(all_members=True) | Q(groups__in=_groups(run.workspace_id, members)),
        workspace_id=run.workspace_id, enabled=True, requires_review=False,
    ).distinct()
