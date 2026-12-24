"""Database-authoritative first installation and automation checks."""

import hashlib
import secrets
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.management.base import CommandError
from django.core.validators import validate_email
from django.db import transaction
from django.utils import timezone

from .models import Installation, Workspace, WorkspaceGroup, WorkspaceMembership


def installation_state(*, lock=False):
    rows = Installation.objects.select_for_update() if lock else Installation.objects
    try:
        state = rows.get(pk=1)
    except Installation.DoesNotExist as error:
        raise CommandError("Missing database installation state") from error
    cleared = not state.token_digest and state.expires_at is None
    if state.status == "complete" and state.admin_id and state.workspace_id and cleared:
        return state
    if state.status == "pending" and state.admin_id is None and not state.workspace_id:
        if state.generation == 0 and cleared:
            return state
        if state.generation and len(state.token_digest) == 64 and state.expires_at is not None:
            return state
    raise CommandError("Unverified database installation state")


def check_empty():
    if get_user_model().objects.exists() or Workspace.objects.exists():
        raise CommandError("Conflicting account or workspace in pending installation")


def bootstrap(state, email, password):
    """Called only with the installation row locked, in the caller's transaction."""
    User = get_user_model()
    try:
        validate_email(email)
        if len(email) > User._meta.get_field("username").max_length:
            raise ValidationError("Email too long")
    except ValidationError as error:
        raise CommandError("BOOTSTRAP_SUPERADMIN_EMAIL must be a valid email address") from error
    try:
        validate_password(password, User(username=email, email=email))
    except ValidationError as error:
        raise CommandError("BOOTSTRAP_SUPERADMIN_PASSWORD does not meet the configured password policy") from error

    if state.status == "complete":
        if not User.objects.filter(pk=state.admin_id, username=email, email=User.objects.normalize_email(email),
                                   is_active=True, is_staff=True, is_superuser=True).exists():
            raise CommandError("Not the original active bootstrap superadmin")
        if not WorkspaceMembership.objects.filter(
            workspace_id=state.workspace_id, user_id=state.admin_id, role="owner",
            workspace__createdBy_id=state.admin_id,
        ).exists():
            raise CommandError("Bootstrap superadmin must own the default workspace")
        if not WorkspaceGroup.objects.filter(
            workspace_id=state.workspace_id, kind="all_members", name="全体成员"
        ).exists():
            raise CommandError("Invalid default workspace all-members group")
        return

    if User.objects.filter(username=email).exists():
        raise CommandError("BOOTSTRAP_SUPERADMIN_EMAIL already belongs to an account that "
                           "is not the active bootstrap superadmin")
    if Workspace.objects.filter(name="Default").exists():
        raise CommandError("Default workspace already belongs to a different bootstrap superadmin")
    check_empty()
    user = User.objects.create_superuser(username=email, email=email, password=password)
    workspace = Workspace.objects.create(createdBy=user, name="Default")
    WorkspaceMembership.objects.create(workspace=workspace, user=user, role="owner")
    WorkspaceGroup.objects.create(workspace=workspace, kind="all_members", name="全体成员", createdBy=user)
    state.status = "complete"
    state.admin_id = user.pk
    state.workspace_id = workspace.pk
    state.token_digest = ""
    state.expires_at = state.window_start = None
    state.attempts = 0
    state.save()


@transaction.atomic
def issue_token(digest, *, rotate):
    state = installation_state(lock=True)
    if state.status == "complete":
        if rotate:
            raise CommandError("Installation is complete")
        return "complete"
    check_empty()
    if state.generation and not rotate:
        return "pending"
    if secrets.compare_digest(digest, state.token_digest):
        raise CommandError("A replacement token must be new")
    state.token_digest = digest
    state.generation += 1
    state.expires_at = timezone.now() + timedelta(minutes=30)
    state.attempts = 0
    state.window_start = None
    state.save()
    return "issued"


@transaction.atomic
def submit(payload):
    state = installation_state(lock=True)
    if state.status == "complete":
        return 409, {"error": "installation_complete"}
    check_empty()
    now = timezone.now()
    if not state.window_start or now >= state.window_start + timedelta(minutes=1):
        state.window_start = now
        state.attempts = 0
    if state.attempts >= 10:
        return 429, {"error": "installation_rate_limited"}
    state.attempts += 1
    state.save(update_fields=["attempts", "window_start"])
    digest = hashlib.sha256(payload.token.encode()).hexdigest()
    if (not state.generation or not state.expires_at or now >= state.expires_at
            or not secrets.compare_digest(digest, state.token_digest)):
        return 400, {"error": "installation_invalid"}
    try:
        with transaction.atomic():
            bootstrap(state, payload.email, payload.password)
    except CommandError:
        return 400, {"error": "installation_invalid"}
    return 200, {"pending": False}
