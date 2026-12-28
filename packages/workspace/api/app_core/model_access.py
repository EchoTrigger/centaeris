"""Use the same current membership and model audience for listing and execution."""

from django.db.models import Exists, OuterRef, Q

from .effective_groups import active_members, effective_group_ids
from .models import WorkspaceModelAccess
from .workspace_resources import models_for_workspace


def authorized_models(workspace_id, user_id, *, purpose="chat", membership_ref=None, run_created_at=None):
    """Check authorization separately from availability for accepted operation receipts."""
    if purpose not in {"chat", "title"}:
        raise ValueError("model_purpose_invalid")
    models = models_for_workspace(workspace_id)
    if workspace_id is None:
        return models.filter(provider__isnull=True)
    members = active_members(workspace_id).filter(user_id=user_id)
    if membership_ref is not None:
        members = members.filter(pk=membership_ref)
    if run_created_at is not None:
        members = members.filter(Q(revoked_at__isnull=True) | Q(revoked_at__lt=run_created_at))
    groups = effective_group_ids(workspace_id, members, issued_at=run_created_at)
    access = WorkspaceModelAccess.objects.filter(
        workspace_id=workspace_id, family_id=OuterRef("familyId"),
    )
    if purpose == "chat":
        access = access.filter(Q(chat_all_members=True) | Q(chat_groups__in=groups))
    else:
        access = access.filter(Q(title_all_members=True) | Q(title_groups__in=groups))
    return models.filter(Exists(members)).filter(Q(provider__isnull=True) | Exists(access))


def selectable_models(workspace_id, user_id, *, issued_at=None):
    return authorized_models(workspace_id, user_id, run_created_at=issued_at).filter(
        Q(provider__isnull=True) | Q(provider__enabled=True, provider__archivedAt__isnull=True),
        enabled=True, isCurrent=True,
    )


def run_model_allowed(run, *, receipt=False):
    if not run.membership_ref:
        return False
    query = authorized_models(
        run.workspace_id, run.user_id, membership_ref=run.membership_ref, run_created_at=run.createdAt,
    )
    if not receipt:
        # A frozen diagnostic run has no external provider or credentials.
        query = query.filter(
            Q(provider__isnull=True)
            | Q(enabled=True, isCurrent=True, provider__enabled=True, provider__archivedAt__isnull=True)
        )
    return query.filter(pk=run.modelConfig_id).exists()


def title_model_allowed(run, model):
    return bool(run.membership_ref and model and authorized_models(
        run.workspace_id, run.user_id, purpose="title", membership_ref=run.membership_ref, run_created_at=run.createdAt,
    ).filter(pk=model.pk, enabled=True, isCurrent=True, provider__enabled=True,
             provider__archivedAt__isnull=True).exists())
