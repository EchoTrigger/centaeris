"""Browser file access and in-conversation attachments have different entry conditions."""
from django.db.models import F

from app_core.assets import source_object_is_granted
from app_core.feature_access import feature_allowed
from app_core.models import SessionAssetLink
from app_core.workspace_access import active_workspace_memberships, source_access_is_at_least, workspace_membership_for


def personal_attachments(user_id, item_id, attachment_id):
    """Resolve membership, link and its current owner in the same database snapshot."""
    return SessionAssetLink.objects.select_related("userLibraryObject").filter(
        pk=attachment_id, userLibraryObject_id=item_id, attachedBy_id=user_id,
        capturedOwnerKind="userLibraryObject", capturedOwnerId=item_id,
        userLibraryObject__owner_id=user_id, userLibraryObject__status="ready",
        userLibraryObject__objectKind__in={"file", "image", "note", "savedArtifact"},
        session__status="active", session__purgeRequestedAt__isnull=True,
        session__owner_id=user_id, session__purpose="interactive", workspace_id=F("session__workspace_id"),
        workspace_id__in=active_workspace_memberships(user_id).values("workspace_id"),
    )


def source_attachment(user, item, attachment_id):
    if item.status != "ready" or not source_object_is_granted(user, item):
        return None
    return SessionAssetLink.objects.filter(
        pk=attachment_id, sourceObject=item, attachedBy=user,
        workspace_id=item.workspace_id, session__workspace_id=item.workspace_id,
        session__status="active", session__purgeRequestedAt__isnull=True,
        session__owner=user, session__purpose="interactive",
        capturedOwnerKind="sourceObject", capturedOwnerId=item.pk,
    ).first()


def can_read_source_file(user, item, attachment_id):
    if attachment_id is not None:
        # The Office preview processor can only render the current source.
        link = source_attachment(user, item, attachment_id)
        return bool(link and link.capturedContentGeneration == item.contentGeneration
                    and link.capturedSha256 == item.sha256 and link.capturedSizeBytes == item.sizeBytes)
    membership = workspace_membership_for(user, item.workspace_id)
    return bool(membership and source_access_is_at_least(membership, item.source, "read")
                and feature_allowed(membership, "library"))
