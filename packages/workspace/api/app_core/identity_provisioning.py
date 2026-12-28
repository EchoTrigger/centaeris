"""First login under the same provider lock as linking and configuration changes."""

from datetime import timedelta
import secrets

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from .identity_contract import SsoRejected, subject_hint
from .login_sessions import digest
from .models import (
    ExternalIdentity, IdentityApplication, IdentityAuditEvent, Workspace, WorkspaceInvitation,
    WorkspaceMembership, normalize_workspace_invitation_email,
)


APPLICATION_LIFETIME = timedelta(days=7)


def subject_digest(provider_id, subject):
    return digest("identity-application." + provider_id, subject)


def application_key(principal):
    return {
        "provider_id": principal.provider_id,
        "subject_digest": subject_digest(principal.provider_id, principal.subject),
    }


def audit_application(application, action, *, actor_id=None, attempt=None):
    IdentityAuditEvent.objects.create(
        action=action, outcome="success", actor_id=actor_id, provider_id=application.provider_id,
        revision=application.revision_id, workspace_id=application.workspace_id,
        resource_type="identity_application", resource_id=str(application.pk),
        **({"request_id": attempt.request_id} if attempt else {}),
    )


def approval_time(principal, provider, attempt, now):
    if not (principal.display_name or principal.login_name):
        raise SsoRejected("sso_profile_invalid")
    IdentityApplication.objects.filter(provider_id=provider.provider_id, expires_at__lte=now).delete()
    # A deployment edit has no admin save transaction to retire the previous
    # revision's applications. A new verified login must start a fresh review.
    key = application_key(principal)
    IdentityApplication.objects.filter(**key).exclude(revision_id=provider.revision).delete()
    application, created = IdentityApplication.objects.get_or_create(**key, defaults={
        "revision_id": provider.revision, "workspace_id": provider.target_workspace_id,
        "display_name": principal.display_name, "login_name": principal.login_name,
        "subject_hint": subject_hint(principal.subject),
        "expires_at": now + APPLICATION_LIFETIME,
    })
    if created:
        audit_application(application, "application_submitted", attempt=attempt)
    if application.revision_id != provider.revision or application.workspace_id != provider.target_workspace_id:
        raise SsoRejected("sso_provider_changed", 403)
    if application.status == "rejected":
        raise SsoRejected("sso_approval_rejected", 403)
    # An authorization already in flight when the administrator approved cannot redeem the grant.
    if application.status == "approved" and attempt.started_at > application.decided_at:
        return application.decided_at
    return None


def check_contact_conflict(principal):
    if not principal.email_hint:
        return
    try:
        email = normalize_workspace_invitation_email(principal.email_hint)
    except ValueError:
        raise SsoRejected("sso_profile_invalid") from None
    if email == principal.subject.strip().lower():
        raise SsoRejected("sso_profile_invalid")
    # Acceptance changes the invitation and creates the account in one commit. Read the invitation first.
    if (WorkspaceInvitation.objects.filter(email=email, status="pending", expires_at__gt=timezone.now()).exists()
            or get_user_model().objects.filter(Q(username__iexact=email) | Q(email__iexact=email)).exists()):
        raise SsoRejected("sso_provisioning_conflict", 409)


def provision_identity(principal, provider, attempt):
    if provider.provisioning_mode not in {"automatic", "approval"}:
        raise SsoRejected("sso_identity_unlinked", 403)
    target = provider.target_workspace_id
    if (not target or target not in (provider.workspace_ids or ())
            or not Workspace.objects.select_for_update().filter(pk=target, status="active").exists()):
        raise SsoRejected("sso_workspace_not_allowed", 403)
    check_contact_conflict(principal)
    now = timezone.now()
    if any(deadline and deadline <= now for deadline in (
        attempt.expires_at, principal.eligible_until, principal.expires_at,
    )):
        raise SsoRejected("sso_session_expired", 401)
    approved_at = None
    if provider.provisioning_mode == "approval":
        approved_at = approval_time(principal, provider, attempt, now)
        if approved_at is None:
            return None
    try:
        with transaction.atomic():
            user = get_user_model().objects.create_user(
                username="external_" + secrets.token_hex(20), first_name=principal.display_name, password=None,
            )
            identity = ExternalIdentity.objects.create(
                user=user, provider_id=provider.provider_id, provider_name=provider.display_name,
                provider_fingerprint=provider.fingerprint, subject=principal.subject, display_name=principal.display_name,
                approved_at=approved_at,
            )
            WorkspaceMembership.objects.create(user=user, workspace_id=target, role="member", provisioned_by=identity.pk)
    except IntegrityError:
        # Discard the tentative account before reading the winner of a subject uniqueness race.
        winner = ExternalIdentity.objects.select_for_update().select_related("user").filter(
            provider_id=provider.provider_id, subject=principal.subject).first()
        if not winner:
            raise
        return winner
    if provider.provisioning_mode == "approval":
        IdentityApplication.objects.filter(**application_key(principal)).delete()
    IdentityAuditEvent.objects.create(
        action="account_provisioned", outcome="success", request_id=attempt.request_id,
        provider_id=provider.provider_id, revision=provider.revision, user_id=user.pk, identity_id=identity.pk,
        resource_type="external_identity", resource_id=identity.pk, workspace_id=target,
    )
    return identity
