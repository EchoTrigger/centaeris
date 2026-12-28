"""Browser file access and in-conversation attachments have different entry conditions."""
from django.db.models import F

from app_core.feature_access import feature_allowed
from app_core.models import SessionAssetLink
from app_core.workspace_access import source_access_is_at_least, workspace_membership_for


def personal_attachment(user, item, attachment_id):
    """Callers select the recorded version before exposing any bytes."""
    link = SessionAssetLink.objects.filter(
        pk=attachment_id, userLibraryObject=item, attachedBy=user,
        capturedOwnerKind="userLibraryObject", capturedOwnerId=item.pk,
        session__owner=user, session__purpose="interactive", workspace_id=F("session__workspace_id"),
    ).first()
    if link and workspace_membership_for(user, link.workspace_id):
        return link
    return None


def can_read_source_file(user, item, attachment_id):
    membership = workspace_membership_for(user, item.workspace_id)
    if not membership or not source_access_is_at_least(membership, item.source, "read"):
        return False
    if attachment_id is None:
        return feature_allowed(membership, "library")
    return item.status == "ready" and SessionAssetLink.objects.filter(
        pk=attachment_id, sourceObject=item, attachedBy=user,
        workspace_id=item.workspace_id, session__workspace_id=item.workspace_id,
        session__owner=user, session__purpose="interactive",
        capturedOwnerKind="sourceObject", capturedOwnerId=item.pk,
        capturedSha256=item.sha256, capturedSizeBytes=item.sizeBytes,
        capturedContentGeneration=item.contentGeneration,
    ).exists()
