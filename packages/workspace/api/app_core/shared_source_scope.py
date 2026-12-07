from django.db.models import QuerySet

from .models import AgentRun, RunMaterialScope, Source, SourceObject, WORKSPACE_ROLES, WorkspaceMembership
from .workspace_access import readable_sources_for_memberships


def _ready_shared_sources(*, workspace_id, user_id, membership_ref, source_ids):
    if not source_ids:
        return Source.objects.none()
    memberships = WorkspaceMembership.objects.filter(
        pk=membership_ref, workspace_id=workspace_id, user_id=user_id,
        workspace__status="active", role__in=WORKSPACE_ROLES,
    )
    return readable_sources_for_memberships(workspace_id, memberships).filter(pk__in=source_ids, status="ready")


def can_select_shared_sources(membership: WorkspaceMembership, source_ids: tuple[str, ...]) -> bool:
    if not source_ids:
        return True
    return _ready_shared_sources(
        workspace_id=membership.workspace_id, user_id=membership.user_id,
        membership_ref=membership.pk, source_ids=source_ids,
    ).count() == len(source_ids)


def shared_source_ids_for_run(run: AgentRun) -> tuple[str, ...]:
    source_ids = RunMaterialScope.objects.filter(agent_run=run).values_list("shared_source_ids", flat=True).first()
    return tuple(source_ids or ())


def authorized_shared_sources(run: AgentRun) -> QuerySet[Source]:
    return _ready_shared_sources(
        workspace_id=run.workspace_id, user_id=run.user_id,
        membership_ref=run.membership_ref, source_ids=shared_source_ids_for_run(run),
    )


def authorized_shared_objects(run: AgentRun) -> QuerySet[SourceObject]:
    return SourceObject.objects.filter(
        workspace_id=run.workspace_id, source_id__in=authorized_shared_sources(run).values("pk"),
        objectType="file", status="ready", deletedAt__isnull=True,
    ).select_related("source")
