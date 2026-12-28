import hashlib
import json
import re
from xml.sax.saxutils import escape

from django.db.models import QuerySet

from .models import AgentRun, RunMaterialScope, Source, SourceObject, WORKSPACE_ROLES, WorkspaceMembership
from .workspace_access import readable_sources_for_memberships


def _ready_shared_sources(*, workspace_id, user_id, membership_ref, source_ids, issued_at=None):
    if not source_ids:
        return Source.objects.none()
    memberships = WorkspaceMembership.objects.filter(
        pk=membership_ref, workspace_id=workspace_id, user_id=user_id,
        workspace__status="active", role__in=WORKSPACE_ROLES,
    )
    return readable_sources_for_memberships(workspace_id, memberships, issued_at=issued_at).filter(
        pk__in=source_ids, status="ready",
    )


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
        membership_ref=run.membership_ref, source_ids=shared_source_ids_for_run(run), issued_at=run.createdAt,
    )


def shared_material_context(run: AgentRun) -> dict | None:
    sources = [
        {"sourceId": source_id, "name": name}
        for source_id, name in authorized_shared_sources(run).order_by("pk").values_list("pk", "name")
    ]
    return {"sources": sources} if sources else None


def shared_material_context_digest(context: dict) -> str:
    encoded = json.dumps(context["sources"], ensure_ascii=False, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def render_shared_material_message(context: dict) -> str:
    lines = [
        "These libraries are available for search. Search only when relevant to the request. "
        "Do not describe them as attachments or mention them in greetings.",
        "<shared_sources>",
    ]
    for source in context["sources"]:
        name = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]", "\ufffd", source["name"])
        escaped = escape(name, {'"': "&quot;", "'": "&apos;", "\r": "&#13;"})
        lines.append(f"  <source>{escaped}</source>")
    lines.append("</shared_sources>")
    return (
        "\n".join(lines) + "\n\n"
        "When the available source text is sufficient to answer the question, answer directly within "
        "the limits of the evidence and cite your sources. Continue investigating only when an "
        "unresolved issue could change the answer."
    )


def authorized_shared_objects(run: AgentRun) -> QuerySet[SourceObject]:
    return SourceObject.objects.filter(
        workspace_id=run.workspace_id, source_id__in=authorized_shared_sources(run).values("pk"),
        objectType="file", status="ready", deletedAt__isnull=True,
    ).select_related("source")
