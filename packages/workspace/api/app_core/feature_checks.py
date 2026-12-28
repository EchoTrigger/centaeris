"""Feature boundaries for account-owned objects shared across workspaces."""
from .feature_access import feature_allowed
from .models import WorkspaceMembership


def personal_library_allowed(user_id):
    # The personal library belongs to the account. Restrict standalone browsing
    # when every available workspace excludes it, never the chat attachment path.
    memberships = WorkspaceMembership.objects.filter(
        user_id=user_id, workspace__status="active", user__is_active=True,
    ).select_related("workspace")
    return not memberships or any(feature_allowed(m, "library") for m in memberships)
