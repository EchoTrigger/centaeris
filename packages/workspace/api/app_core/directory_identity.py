"""Join an independently verified sign-in to one directory record in its own namespace."""
import re
from uuid import UUID

from django.contrib.auth import get_user_model
from django.db.models import F
from django.utils import timezone

from .identity_contract import SsoRejected
from .identity_provisioning import subject_digest
from .identity_sync import _disable, apply_subject_status
from .models import (
    DirectoryConnection, DirectoryUser, ExternalIdentity, IdentityAuditEvent, IdentitySubjectState,
    WorkspaceMembership,
)


_TENANT = "http://schemas.microsoft.com/identity/claims/tenantid"
_OBJECT = "http://schemas.microsoft.com/identity/claims/objectidentifier"
DIRECTORY_ATTRIBUTES = {_TENANT, _OBJECT, "scimId"}


def _guid(value):
    if isinstance(value, str) and len(value) == 36:
        try:
            normalized = str(UUID(value))
        except ValueError:
            return None
        if value.lower() == normalized:
            return normalized
    return None


def entra_tenant(provider) -> str | None:
    """Identify a single enrolled tenant from the trusted issuer, never from a profile."""
    if provider.protocol == "oidc":
        found = re.fullmatch(r"https://login\.microsoftonline\.com/([^/]+)/v2\.0/?", provider.issuer)
    elif provider.protocol == "saml":
        found = re.fullmatch(r"https://sts\.windows\.net/([^/]+)/?", provider.idp_entity_id)
    else:
        return None
    return _guid(found[1]) if found else None


def directory_identifier(provider, signed):
    """Only accept the ID token or signed assertion. The login subject remains independent."""
    tenant = entra_tenant(provider)
    if tenant:
        tid, oid = ("tid", "oid") if provider.protocol == "oidc" else (_TENANT, _OBJECT)
        return _guid(signed.get(oid)) if _guid(signed.get(tid)) == tenant else None
    issuer = provider.issuer if provider.protocol == "oidc" else provider.idp_entity_id
    if re.match(r"https://(?:login\.microsoftonline\.com|sts\.windows\.net)(?:[/:]|$)", issuer, re.I):
        # A Microsoft authority without a fixed tenant cannot use a custom key.
        return None
    value = signed.get("scimId")
    if isinstance(value, str) and 0 < len(value) <= 255 and value.strip() == value and "\x00" not in value:
        return value
    return None


def _save_link(user, identity):
    user.identity = identity
    if identity:
        user.linked_user_id = identity.user_id
    user.save(update_fields=["identity", "linked_user_id", "previous_identity_id"])
    # Unlinking and linking again can leave every count unchanged.
    DirectoryConnection.objects.filter(pk=user.connection_id).update(generation=F("generation") + 1)


def directory_sign_in(registration, principal, attempt):
    """The caller holds the provider lock until both association and admission commit."""
    if registration.protocol not in {"oidc", "saml"}:
        return None
    connection = DirectoryConnection.objects.select_for_update().filter(provider=registration).first()
    if not connection:
        return None
    if connection.managed_at and attempt.started_at <= connection.managed_at:
        raise SsoRejected("sso_state_invalid")
    key = subject_digest(registration.pk, principal.subject)
    users = DirectoryUser.objects.select_for_update().filter(connection=connection)
    previous = users.filter(subject_digest=key).first()
    if previous and (previous.external_id != principal.directory_id or previous.deleted_at):
        if connection.managed:
            raise SsoRejected("sso_identity_conflict", 409)
        # A stale trial match must count as unlinked during activation. Keep the
        # original subject reservation, even if another directory entry has that name.
        if previous.identity_id:
            _save_link(previous, None)
        return None
    user = previous
    if not user and principal.directory_id:
        user = users.filter(external_id=principal.directory_id, deleted_at__isnull=True).first()
    if not user or not user.active:
        if connection.managed:
            raise SsoRejected("sso_account_unavailable", 403)
        return None
    if user.subject_digest and user.subject_digest != key:
        if connection.managed:
            raise SsoRejected("sso_identity_conflict", 409)
        return None
    if connection.managed and user.linked_user_id and not user.identity_id and attempt.purpose != "link":
        raise SsoRejected("sso_identity_conflict", 409)
    if attempt.started_at <= user.status_changed_at:
        if connection.managed:
            raise SsoRejected("sso_state_invalid")
        return None
    # Approval may precede account creation. A stop must still find that application.
    if not user.subject_digest:
        user.subject_digest = key
        user.save(update_fields=["subject_digest"])
    return user


def _retarget_admission(user, identity):
    # Only an existing membership granted by that exact link can follow it.
    # A manual invitation has independent provenance. Keep the old cutoff.
    WorkspaceMembership.all_objects.filter(
        user_id=identity.user_id, provisioned_by=user.previous_identity_id,
    ).update(provisioned_by=identity.pk, suspended_at=None)
    user.previous_identity_id = ""


def reconcile_directory_links(connection):
    """Apply re-links made during setup only when management takes effect."""
    if not connection.managed:
        return
    registration = connection.provider
    pending = DirectoryUser.objects.select_for_update(of=("self",)).select_related("identity").filter(
        connection=connection, identity__isnull=False,
    ).exclude(previous_identity_id="").order_by("linked_user_id")
    for user in pending:
        identity = user.identity
        if (not user.active or user.deleted_at or user.linked_user_id != identity.user_id
                or identity.provider_id != registration.pk or identity.provider_fingerprint != registration.fingerprint
                or user.subject_digest != subject_digest(registration.pk, identity.subject)
                or not get_user_model().objects.select_for_update().filter(pk=identity.user_id, is_active=True).exists()
                or IdentitySubjectState.objects.filter(
                    provider=registration, subject_digest=user.subject_digest, enabled=False,
                ).exists()):
            raise SsoRejected("directory_not_ready", 409)
        _retarget_admission(user, identity)
        user.save(update_fields=["previous_identity_id"])


def bind_directory_user(user, identity):
    if not user or user.identity_id == identity.pk:
        return
    if user.identity_id or user.linked_user_id not in (None, identity.user_id):
        if user.connection.managed:
            raise SsoRejected("sso_identity_conflict", 409)
        return
    if user.previous_identity_id and user.connection.managed:
        _retarget_admission(user, identity)
    _save_link(user, identity)


def detach_directory_user(identity):
    user = DirectoryUser.objects.select_for_update(of=("self",)).select_related("connection").filter(
        connection_id=identity.provider_id, linked_user_id=identity.user_id,
        subject_digest=subject_digest(identity.provider_id, identity.subject),
    ).first()
    if not user:
        return
    # Several trial links can come and go before management resumes. Keep the
    # original admission reference until it has actually been transferred.
    if not user.previous_identity_id:
        user.previous_identity_id = identity.pk
    _save_link(user, None)
    if not user.connection.managed:
        return
    now = timezone.now()
    _disable(identity, now)
    # Keep a cutoff for earlier requests even if this person explicitly links again.
    state, _ = IdentitySubjectState.objects.get_or_create(
        provider_id=identity.provider_id, subject_digest=user.subject_digest,
        defaults={"observed_at": now, "enabled": user.active and not user.deleted_at},
    )
    state.changed_at = now
    state.save(update_fields=["changed_at"])


def check_directory_approval(application):
    if not DirectoryConnection.objects.filter(pk=application.provider_id, managed=True).exists():
        return
    if not DirectoryUser.objects.filter(
        connection_id=application.provider_id, subject_digest=application.subject_digest,
        status_changed_at__lt=application.created_at, active=True, deleted_at__isnull=True,
    ).exists():
        raise SsoRejected("identity_application_unavailable", 409)


def apply_directory_status(connection, user):
    """Apply an explicit activation or stop inside the SCIM write transaction."""
    if not connection.managed or not user.subject_digest:
        return
    registration = connection.provider
    key = user.subject_digest
    if user.connection_id != connection.pk:
        raise SsoRejected("sso_identity_conflict", 409)
    identity = None
    if user.identity_id:
        identity = ExternalIdentity.objects.select_for_update().filter(
            pk=user.identity_id, user_id=user.linked_user_id, provider_id=registration.pk,
            provider_fingerprint=registration.fingerprint,
        ).first()
        if not identity or subject_digest(registration.pk, identity.subject) != key:
            raise SsoRejected("sso_identity_conflict", 409)
    state = IdentitySubjectState.objects.filter(provider=registration, subject_digest=key).first()
    enabled = user.active and user.deleted_at is None
    if apply_subject_status(registration, key, identity, state, enabled=enabled,
                            observed_at=user.status_changed_at, now=timezone.now()):
        IdentityAuditEvent.objects.create(
            action="identity_enabled" if enabled else "identity_disabled", outcome="success",
            provider_id=registration.pk, revision=registration.active_revision,
            user_id=user.linked_user_id, identity_id=user.identity_id or "",
            resource_type="directory_user", resource_id=str(user.pk),
        )
