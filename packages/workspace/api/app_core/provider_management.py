"""Administration of the active sign-in revision and its deployment-bound client."""

from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from .directory_identity import check_directory_approval
from .identity import audit_identity, locked_actor, register_provider, require_installation
from .identity_contract import SsoRejected, check_registration
from .identity_provisioning import audit_application
from .login_sessions import digest
from .managed_oauth import parse_configuration
from .models import (
    IdentityApplication, IdentityProviderConfiguration, IdentityProviderRegistration, SsoAuthorizationAttempt, Workspace,
)
from .sso_config import deployment_providers, provider_for


def revision_token(revision, registration):
    generation = registration.access_revision if registration else 0
    return digest("provider-access", f"{revision}:{generation}")


def require_admin(request):
    """Inside a transaction, lock the provider before the actor and browser session."""
    require_installation()
    users = get_user_model().objects.select_for_update().in_bulk([request.user.pk])
    if not locked_actor(request, users):
        raise SsoRejected("authentication_required", 401)
    if not users[request.user.pk].is_superuser:
        raise SsoRejected("superuser_required", 403)


@transaction.atomic
def decide_application(request, application_id, decision):
    registration = IdentityProviderRegistration.objects.select_for_update(of=("self",)).filter(
        identityapplication=application_id).first()
    require_admin(request)
    if not registration:
        raise SsoRejected("identity_application_not_found", 404)
    source = provider_for(registration.pk).source
    check_registration(registration, source)
    application = IdentityApplication.objects.select_for_update().filter(
        pk=application_id, provider=registration, revision_id=source.revision,
        workspace_id=source.target_workspace_id, workspace__status="active", status="pending",
    ).first()
    now = timezone.now()
    if source.provisioning_mode != "approval" or not application or application.expires_at <= now:
        raise SsoRejected("identity_application_unavailable", 409)
    if decision == "approve":
        check_directory_approval(application)
    application.status = "approved" if decision == "approve" else "rejected"
    application.decided_at = now
    application.display_name = application.login_name = application.subject_hint = ""
    application.save(update_fields=["status", "decided_at", "display_name", "login_name", "subject_hint"])
    audit_application(application, "application_" + application.status, actor_id=request.user.pk)


def check_current(source):
    if source.owner != "database":
        return None
    row = IdentityProviderConfiguration.objects.filter(
        provider_id=source.provider_id, active=True, revision_id=source.revision,
    ).first()
    if not row:
        raise SsoRejected("identity_provider_changed", 409)
    return parse_configuration(row.configuration)


def check_workspaces(configuration, *, lock=False):
    ids = configuration.workspace_ids
    workspaces = Workspace.objects.filter(pk__in=ids, status="active").order_by("pk")
    if lock:
        workspaces = workspaces.select_for_update()
    if len(list(workspaces.values_list("pk", flat=True))) != len(ids):
        raise SsoRejected("identity_provider_workspace_invalid")


def check_edit(source, revision, row):
    if row is None:
        if revision is not None:
            raise SsoRejected("sso_provider_not_found", 404)
        return None
    if row.owner != "database":
        raise SsoRejected("identity_provider_read_only", 409)
    current = IdentityProviderConfiguration.objects.filter(provider=row, active=True).first()
    if not current or revision != revision_token(current.revision_id, row):
        raise SsoRejected("identity_provider_changed", 409)
    if row.protocol != source.protocol or row.fingerprint != source.fingerprint:
        raise SsoRejected("identity_provider_namespace_conflict", 409)
    return current


def validate_configuration(request, provider_id, revision, configuration):
    if any(item.provider_id == provider_id for item in deployment_providers()):
        raise SsoRejected("identity_provider_read_only", 409)
    provider = configuration.resolve(provider_id)
    check_workspaces(configuration)
    with transaction.atomic():
        row = IdentityProviderRegistration.objects.select_for_update().filter(pk=provider_id).first()
        require_admin(request)
        check_edit(provider.source, revision, row)
    return provider


@transaction.atomic
def save_configuration(request, provider, revision):
    # The HTTPS probes ran outside this transaction. Recheck the references and the editor's version.
    source = provider.configuration.resolve(provider.provider_id).source
    row, created = IdentityProviderRegistration.objects.select_for_update().get_or_create(
        provider_id=source.provider_id,
        defaults={"protocol": source.protocol, "owner": source.owner, "fingerprint": source.fingerprint,
                  "enabled": False})
    require_admin(request)
    current = check_edit(source, revision, None if created else row)
    check_workspaces(provider.configuration, lock=True)
    if current and current.revision_id == source.revision:
        return row
    register_provider(source)
    if current:
        current.active = False
        current.save(update_fields=["active"])
        IdentityApplication.objects.filter(provider=row).delete()
    IdentityProviderConfiguration.objects.update_or_create(
        revision_id=source.revision, provider=row,
        defaults={"configuration": provider.configuration.revision_data(), "active": True})
    row.access_revision += 1
    row.active_revision = source.revision
    row.save(update_fields=["access_revision", "active_revision"])
    SsoAuthorizationAttempt.objects.filter(provider_id=row.pk).update(expires_at=timezone.now())
    audit_identity("provider_configured", provider=source, actor_id=request.user.pk)
    return row
