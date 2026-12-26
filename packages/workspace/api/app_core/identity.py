"""Verified external principals, provider registrations and explicit local associations."""

from django.conf import settings
from django.contrib.auth import get_user_model, login, logout
from django.core.management.base import CommandError
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.crypto import constant_time_compare

from .identity_contract import IdentitySource, SsoRejected, VerifiedIdentity
from .installation import installation_state
from .models import (
    BrowserLoginSession, ExternalIdentity, IdentityAuditEvent, IdentityProviderRegistration, IdentityProviderRevision,
)
from .sso_config import provider_for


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


def check_registration(registration, provider: IdentitySource):
    if (registration is None or registration.provider_id != provider.provider_id
            or registration.protocol != provider.protocol or registration.owner != provider.owner
            or registration.fingerprint != provider.fingerprint):
        raise SsoRejected("sso_provider_changed", 403)


def register_provider(provider: IdentitySource, *, using=None):
    with transaction.atomic(using=using):
        registration, _ = IdentityProviderRegistration.objects.using(using).get_or_create(
            provider_id=provider.provider_id, defaults={
                "protocol": provider.protocol, "owner": provider.owner, "fingerprint": provider.fingerprint,
            })
        check_registration(registration, provider)
        revision, created = IdentityProviderRevision.objects.using(using).get_or_create(
            revision=provider.revision, defaults={"provider_id": registration.pk})
        if revision.provider_id != registration.pk:
            raise SsoRejected("sso_provider_changed", 403)
        if created:
            audit_identity("provider_revision_observed", provider=provider, using=using)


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
    if lock and not BrowserLoginSession.objects.select_for_update().filter(
        Q(expire_date__isnull=True) | Q(expire_date__gt=timezone.now()),
        session_key=request.session.session_key,
    ).exists():
        raise RevokedLogin()
    identity_id = request.session.get("externalIdentityId")
    if not identity_id:
        return
    identity = ExternalIdentity.objects.filter(pk=identity_id, user_id=request.user.pk).first()
    if identity is None:
        raise RevokedLogin()
    try:
        provider = provider_for(identity.provider_id).source
        check_registration(IdentityProviderRegistration.objects.filter(pk=provider.provider_id).first(), provider)
        if provider.fingerprint != identity.provider_fingerprint:
            raise SsoRejected("sso_provider_changed", 403)
    except SsoRejected as error:
        raise RevokedLogin(identity, error.code) from None


def login_session_valid(request, *, lock=False):
    try:
        require_login_session(request, lock=lock)
    except RevokedLogin as error:
        error.sign_out(request)
        return False
    return True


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


@transaction.atomic
def associate_identity(request, principal: VerifiedIdentity, attempt, provider: IdentitySource):
    require_installation()
    if (attempt.purpose not in principal.capabilities
            or any(key not in provider.allowed_attributes for key, _ in principal.attributes)):
        raise SsoRejected("sso_profile_invalid")
    if (principal.provider_id != attempt.provider_id or provider.provider_id != attempt.provider_id
            or provider.fingerprint != attempt.provider_fingerprint or provider.revision != attempt.provider_revision):
        raise SsoRejected("sso_provider_changed", 403)
    registration = IdentityProviderRegistration.objects.select_for_update().filter(pk=principal.provider_id).first()
    check_registration(registration, provider)
    if attempt.purpose == "link":
        identity = link_identity(request, principal, attempt, provider.display_name)
        audit_identity("link", identity=identity, attempt=attempt)
        return
    identity = ExternalIdentity.objects.select_for_update().select_related("user").filter(
        provider_id=principal.provider_id, subject=principal.subject).first()
    if not identity:
        raise SsoRejected("sso_identity_unlinked", 403)
    if identity.provider_fingerprint != registration.fingerprint:
        raise SsoRejected("sso_provider_changed", 403)
    if not identity.user.is_active:
        raise SsoRejected("sso_account_unavailable", 403)
    identity.last_login_at = timezone.now()
    identity.display_name = principal.display_name
    identity.save(update_fields=["last_login_at", "display_name"])
    audit_identity("login", identity=identity, attempt=attempt)
    login(request, identity.user, backend=settings.AUTHENTICATION_BACKENDS[0])
    request.session["externalIdentityId"] = identity.pk


@transaction.atomic
def unlink_identity(request, identity_id, password):
    user = get_user_model().objects.select_for_update().filter(pk=request.user.pk, is_active=True).first()
    if not user or not user.has_usable_password():
        raise SsoRejected("sso_local_login_required", 409)
    if not user.check_password(password):
        raise SsoRejected("account_current_password_invalid", 403)
    identity = ExternalIdentity.objects.filter(pk=identity_id, user=user).first()
    if not identity:
        raise SsoRejected("sso_identity_not_found", 404)
    signed_out = request.session.get("externalIdentityId") == identity.pk
    audit_identity("unlink", identity=identity, actor_id=user.pk)
    identity.delete()
    if signed_out:
        logout(request)
    return {"ok": True, "signedOut": signed_out}
