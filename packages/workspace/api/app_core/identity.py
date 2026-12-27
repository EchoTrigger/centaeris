"""Verified external principals, provider registrations and explicit local associations."""

from datetime import timedelta
import secrets

from django.contrib.auth import get_user_model, logout
from django.core.management.base import CommandError
from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.crypto import constant_time_compare

from .directory_identity import bind_directory_user, detach_directory_user, directory_sign_in
from .identity_contract import (
    IdentitySource, SsoRejected, VerifiedIdentity, attribute_value, check_namespace, check_registration,
)
from .identity_groups import reconcile_identity_groups, revoke_identity_matches
from .identity_provisioning import application_key, provision_identity
from .installation import installation_state
from .login_sessions import audit_login, check_logout_window, digest, establish_login, external_source
from .models import (
    BrowserLoginSession, ExternalIdentity, IdentityApplication, IdentityAuditEvent,
    IdentityProviderRegistration, IdentityProviderRevision, SsoAuthorizationAttempt, WorkspaceMembership,
)
from .sso_config import administrative_sources, provider_for, providers


def require_installation():
    try:
        state = installation_state()
    except CommandError:
        raise SsoRejected("installation_unavailable", 503) from None
    if state.status != "complete":
        raise SsoRejected("installation_required", 403)


def audit_identity(action, *, provider=None, identity=None, attempt=None, actor_id=None, reason="", using=None):
    """Accept only configured providers and resolved records, never request paths or profiles."""
    provider_id = provider.provider_id if provider else ""
    if identity:
        provider_id = identity.provider_id
    identity_id = identity.pk if identity else ""
    revision = provider.revision if provider else ""
    IdentityAuditEvent.objects.using(using).create(
        action=action, outcome="rejected" if reason else "success", reason_code=reason,
        actor_id=attempt.actor_id if attempt else actor_id, user_id=identity.user_id if identity else None,
        provider_id=provider_id, identity_id=identity_id,
        resource_type="external_identity" if identity else "identity_provider",
        resource_id=identity_id or provider_id,
        revision=attempt.provider_revision if attempt else revision,
        **({"request_id": attempt.request_id} if attempt else {}),
    )


def register_provider(provider: IdentitySource, *, using=None):
    with transaction.atomic(using=using):
        registration, _ = IdentityProviderRegistration.objects.using(using).get_or_create(
            provider_id=provider.provider_id, defaults={
                "protocol": provider.protocol, "owner": provider.owner, "fingerprint": provider.fingerprint,
                "active_revision": provider.revision,
            })
        check_namespace(registration, provider)
        revision, created = IdentityProviderRevision.objects.using(using).get_or_create(
            revision=provider.revision, defaults={"provider_id": registration.pk})
        if revision.provider_id != registration.pk:
            raise SsoRejected("sso_provider_changed", 403)
        if created:
            audit_identity("provider_revision_observed", provider=provider, using=using)


def configured_sources(*, include_disabled=False):
    """Only the registered owner can publish a provider in its identity namespace."""
    sources = list(administrative_sources()) if include_disabled else [item.source for item in providers()]
    registrations = IdentityProviderRegistration.objects.in_bulk([item.provider_id for item in sources])
    for source in sources:
        row = registrations.get(source.provider_id)
        if row:
            try:
                check_namespace(row, source)
            except SsoRejected:
                continue
            if not row.enabled and not include_disabled:
                continue
        # A newly configured source is available before its first authorization.
        yield source, row


class RevokedLogin(Exception):
    def __init__(self, identity=None, reason="sso_state_invalid"):
        self.identity = identity
        self.reason = reason

    def sign_out(self, request):
        audit_identity("session", identity=self.identity, actor_id=request.user.pk, reason=self.reason)
        logout(request)


def require_login_session(request, *, lock=False):
    # At a write boundary the user is already locked, as in unlink_identity.
    # Also serialize against logout while a provider exchange was in flight.
    identity_id = request.session.get("externalIdentityId", "")
    if not lock and not identity_id:
        return
    sessions = BrowserLoginSession.objects
    if lock:
        sessions = sessions.select_for_update()
    row = sessions.filter(pk=request.session.session_key, user_id=request.user.pk).first()
    if (row is None or row.external_identity_id != identity_id
            or (row.expire_date and row.expire_date <= timezone.now())):
        raise RevokedLogin()
    if identity_id:
        identity = ExternalIdentity.objects.filter(pk=identity_id, user_id=request.user.pk).first()
        try:
            request.login_source = external_source(row, identity)
        except SsoRejected as error:
            raise RevokedLogin(identity, error.code) from None
    request.browser_login = row


def login_session_valid(request, *, lock=False):
    try:
        require_login_session(request, lock=lock)
    except RevokedLogin as error:
        error.sign_out(request)
        return False
    return True


def locked_actor(request, users):
    actor = users.get(request.user.pk)
    return (actor and actor.is_active
            and constant_time_compare(actor.get_session_auth_hash(), request.user.get_session_auth_hash())
            and login_session_valid(request, lock=True))


def link_identity(request, principal, attempt, provider_name):
    actor = get_user_model().objects.select_for_update().filter(pk=attempt.actor_id, is_active=True).first()
    if not actor or not constant_time_compare(actor.get_session_auth_hash(), attempt.actor_auth_hash):
        raise SsoRejected("sso_state_invalid")
    require_login_session(request, lock=True)
    existing = ExternalIdentity.objects.filter(provider_id=principal.provider_id, subject=principal.subject).first()
    if existing:
        if existing.user_id != actor.pk or existing.provider_fingerprint != attempt.provider_fingerprint:
            raise SsoRejected("sso_identity_conflict", 409)
        return existing
    try:
        return ExternalIdentity.objects.create(
            user=actor, provider_id=principal.provider_id, provider_name=provider_name,
            provider_fingerprint=attempt.provider_fingerprint, subject=principal.subject,
            display_name=principal.display_name,
        )
    except IntegrityError:
        raise SsoRejected("sso_identity_conflict", 409) from None


def check_subject_status(principal, attempt):
    from .models import IdentitySubjectState

    status = IdentitySubjectState.objects.filter(**application_key(principal)).first()
    if status and not status.enabled:
        raise SsoRejected("sso_account_unavailable", 403)
    if status and status.changed_at and attempt.started_at <= status.changed_at:
        raise SsoRejected("sso_state_invalid")


@transaction.atomic
def associate_identity(request, principal: VerifiedIdentity, attempt):
    registration = IdentityProviderRegistration.objects.select_for_update().filter(pk=attempt.provider_id).first()
    provider = provider_for(attempt.provider_id).source
    require_installation()
    attribute_names = {name for name, _ in principal.attributes}
    if (attempt.purpose not in principal.capabilities
            or len(attribute_names) != len(principal.attributes)
            or any(attribute_value(value) != value or value is None for _, value in principal.attributes)
            or attribute_names & principal.invalid_attributes
            or not (attribute_names | principal.invalid_attributes) <= provider.allowed_attributes):
        raise SsoRejected("sso_profile_invalid")
    if (principal.provider_id != attempt.provider_id or provider.provider_id != attempt.provider_id
            or provider.fingerprint != attempt.provider_fingerprint or provider.revision != attempt.provider_revision):
        raise SsoRejected("sso_provider_changed", 403)
    check_registration(registration, provider)
    check_logout_window(principal, attempt)
    check_subject_status(principal, attempt)
    # Disabling and restoring a source during the exchange must not revive its old callback.
    if not SsoAuthorizationAttempt.objects.filter(pk=attempt.pk, expires_at__gt=timezone.now()).exists():
        raise SsoRejected("sso_state_invalid")
    directory_user = directory_sign_in(registration, principal, attempt)
    if attempt.purpose == "link":
        identity = link_identity(request, principal, attempt, provider.display_name)
        bind_directory_user(directory_user, identity)
        if provider.provisioning_mode == "approval":
            IdentityApplication.objects.filter(**application_key(principal)).delete()
        audit_identity("link", identity=identity, attempt=attempt)
        return
    identity = ExternalIdentity.objects.select_for_update().select_related("user").filter(
        provider_id=principal.provider_id, subject=principal.subject).first()
    resume_id = request.session.pop("resumeIdentityId", None)
    if attempt.actor_id is not None and (
        not identity or resume_id != identity.pk or identity.user_id != attempt.actor_id
        or not constant_time_compare(identity.user.get_session_auth_hash(), attempt.actor_auth_hash)
    ):
        raise SsoRejected("sso_state_invalid")
    if not BrowserLoginSession.objects.select_for_update().filter(
        pk=request.session.session_key, user_id__isnull=True, expire_date__gt=timezone.now(),
    ).exists():
        raise RevokedLogin()
    if not identity:
        identity = provision_identity(principal, provider, attempt)
        if identity is None:
            # Commit the application without creating a user or an authenticated session.
            return "sso_approval_pending"
    # A later callback may already have redeemed and removed the application.
    if identity.approved_at is not None and attempt.started_at <= identity.approved_at:
        raise SsoRejected("sso_state_invalid")
    if identity.provider_fingerprint != registration.fingerprint:
        raise SsoRejected("sso_provider_changed", 403)
    if not identity.user.is_active:
        raise SsoRejected("sso_account_unavailable", 403)
    if provider.workspace_ids is not None and not WorkspaceMembership.objects.select_for_update().filter(
        user_id=identity.user_id, workspace_id__in=provider.workspace_ids, workspace__status="active",
    ).exists():
        raise SsoRejected("sso_workspace_not_allowed", 403)
    bind_directory_user(directory_user, identity)
    reconcile_identity_groups(identity, provider, registration, principal, attempt, directory_user=directory_user)
    identity.last_login_at = timezone.now()
    identity.display_name = principal.display_name
    identity.save(update_fields=["last_login_at", "display_name"])
    audit_identity("login", identity=identity, attempt=attempt)
    establish_login(request, identity.user, identity=identity, provider=provider, principal=principal)


@transaction.atomic
def unlink_identity(request, identity_id, password):
    # Use the same provider-first lock order as login and personnel updates.
    provider_id = ExternalIdentity.objects.filter(
        pk=identity_id, user_id=request.user.pk,
    ).values_list("provider_id", flat=True).first()
    if provider_id:
        IdentityProviderRegistration.objects.select_for_update().get(pk=provider_id)
    user = get_user_model().objects.select_for_update().filter(pk=request.user.pk, is_active=True).first()
    if not user or not user.has_usable_password():
        raise SsoRejected("sso_local_login_required", 409)
    require_login_session(request, lock=True)
    if not user.check_password(password):
        raise SsoRejected("account_current_password_invalid", 403)
    identity = ExternalIdentity.objects.filter(pk=identity_id, user=user).first()
    if not identity:
        raise SsoRejected("sso_identity_not_found", 404)
    signed_out = request.session.get("externalIdentityId") == identity.pk
    revoke_identity_matches(identity, user.pk)
    detach_directory_user(identity)
    audit_identity("unlink", identity=identity, actor_id=user.pk)
    identity.delete()
    if signed_out:
        logout(request)
    return {"ok": True, "signedOut": signed_out}


REAUTHENTICATION_LIFETIME = timedelta(minutes=5)


def _proof_session(request):
    actor = get_user_model().objects.select_for_update().filter(pk=request.user.pk, is_active=True).first()
    if not actor or not constant_time_compare(actor.get_session_auth_hash(), request.user.get_session_auth_hash()):
        raise RevokedLogin()
    require_login_session(request, lock=True)
    if not request.browser_login.external_identity_id:
        raise SsoRejected("sso_reauthentication_required", 403)
    return request.browser_login


@transaction.atomic
def issue_reauthentication_proof(request, principal: VerifiedIdentity, *, purpose):
    """For an adapter that verified an explicit reauthentication, never an OAuth profile."""
    row = _proof_session(request)
    now = timezone.now()
    authenticated = principal.authenticated_at
    if (not purpose or "reauthenticate" not in principal.capabilities or not authenticated
            or authenticated <= (row.reauthenticated_at or row.authenticated_at) or authenticated > now
            or not ExternalIdentity.objects.filter(pk=row.external_identity_id, user_id=row.user_id,
                provider_id=principal.provider_id, subject=principal.subject).exists()):
        raise SsoRejected("sso_reauthentication_required", 403)
    deadline = min(value for value in (
        authenticated + REAUTHENTICATION_LIFETIME, row.expire_date, principal.expires_at, principal.eligible_until,
    ) if value is not None)
    if deadline <= now:
        raise SsoRejected("sso_reauthentication_required", 403)
    proof = secrets.token_urlsafe(32)
    row.reauthenticated_at = authenticated
    row.proof_digest = digest("reauthentication." + purpose, proof)
    row.proof_expires_at = deadline
    row.save(update_fields=["reauthenticated_at", "proof_digest", "proof_expires_at"])
    audit_login("reauthenticated", row, request.user.pk)
    return proof


@transaction.atomic
def consume_reauthentication_proof(request, *, purpose, proof):
    """Call inside the protected operation's transaction so only one consumer can commit."""
    row = _proof_session(request)
    if (not row.proof_digest or not row.proof_expires_at or row.proof_expires_at <= timezone.now()
            or not constant_time_compare(row.proof_digest, digest("reauthentication." + purpose, proof))):
        raise SsoRejected("sso_reauthentication_required", 403)
    row.proof_digest = ""
    row.proof_expires_at = None
    row.save(update_fields=["proof_digest", "proof_expires_at"])
    audit_login("reauthentication_consumed", row, request.user.pk)
