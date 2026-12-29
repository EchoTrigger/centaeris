"""Configure one Workspace model quota while keeping past usage attached to its ID."""
from datetime import UTC, datetime, timedelta
import re
from typing import Annotated, Literal

from django.contrib.auth import get_user_model
from django.db import connection, transaction
from pydantic import AwareDatetime, BaseModel, BeforeValidator, ConfigDict, Field, model_validator
from pydantic.alias_generators import to_camel

from .models import ModelConfig, ModelQuota, WorkspaceGroup, WorkspaceMembership
from .workspace_access import WORKSPACE_ADMIN_ROLES, locked_workspace_membership_for


def _parse_instant(value):
    # Require an explicit offset and reject precision that PostgreSQL would lose.
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,6})?(Z|[+-][0-9]{2}:[0-5][0-9])",
        value,
    ):
        raise ValueError("quota_timestamp_required")
    return datetime.fromisoformat(value)


_Instant = Annotated[AwareDatetime, BeforeValidator(_parse_instant)]
_Reference = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")]
_TokenLimit = Annotated[int, Field(ge=0, le=2**63 - 1)]


class _Terms(BaseModel):
    model_config = ConfigDict(
        strict=True, extra="forbid", alias_generator=to_camel, hide_input_in_errors=True,
    )

    limit: _TokenLimit | None = None
    enabled: bool | None = None
    valid_until: _Instant | None = None
    temporary_limit: _TokenLimit | None = None
    temporary_from: _Instant | None = None
    temporary_until: _Instant | None = None

    @model_validator(mode="after")
    def complete_terms(self):
        temporary = {"temporary_limit", "temporary_from", "temporary_until"}
        if self.model_fields_set & temporary and not temporary <= self.model_fields_set:
            raise ValueError("quota_incomplete_temporary_limit")
        if any(getattr(self, key) is None for key in self.model_fields_set & {"limit", "enabled"}):
            raise ValueError("quota_invalid_terms")
        return self


class _Create(_Terms):
    limit: _TokenLimit
    scope: Literal["member", "shared"]
    group_id: _Reference | None = None
    user_id: int | None = Field(default=None, gt=0, le=2**63 - 1)
    family_id: _Reference | None = None
    window_kind: Literal["rolling", "fixed", "day", "week", "month"]
    duration_seconds: int | None = Field(default=None, gt=0, le=2**31 - 1)
    anchor_at: _Instant | None = None
    time_zone: str = Field(default="UTC", min_length=1, max_length=64)
    reset_day: int = Field(default=1, ge=1, le=31)
    reset_minute: int = Field(default=0, ge=0, lt=1440)
    valid_from: _Instant | None = None


class _Update(_Terms):
    id: _Reference


def _create(workspace_id, rule):
    if rule.time_zone != "UTC":
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1 FROM pg_timezone_names WHERE name = %s", [rule.time_zone])
            if not cursor.fetchone():
                raise ValueError("quota_unknown_timezone")
    # The workspace row serializes creates. A new limit, expiry or activation
    # date for this same pool must never create a second balance.
    identity = rule.model_dump(by_alias=True, exclude={*_Terms.model_fields, "group_id", "user_id", "valid_from"})
    identity.update(workspace_id=workspace_id, group_id=rule.group_id, user_id=rule.user_id)
    if rule.window_kind == "fixed" and rule.anchor_at is not None and rule.duration_seconds:
        # Anchors a whole number of periods apart describe the same boundaries.
        # Store one representative for both duplicate detection and precedence.
        epoch = datetime(1970, 1, 1, tzinfo=UTC)
        period = timedelta(seconds=rule.duration_seconds)
        identity["anchorAt"] = epoch + (rule.anchor_at - epoch) % period
    if ModelQuota.objects.filter(**identity).exists():
        raise ValueError("quota_already_configured")
    return ModelQuota(**identity, validFrom=rule.valid_from)


def _check_target(quota):
    if quota.group_id and not WorkspaceGroup.objects.select_for_update().filter(
        workspace_id=quota.workspace_id, pk=quota.group_id,
    ).exists():
        raise ValueError("quota_group_invalid")
    if quota.user_id and not WorkspaceMembership.objects.select_for_update(of=("self",)).filter(
        workspace_id=quota.workspace_id, user_id=quota.user_id, user__is_active=True,
    ).exists():
        raise ValueError("quota_member_invalid")
    if quota.familyId and not ModelConfig.objects.select_for_update(of=("self",)).filter(
        isCurrent=True, provider__workspace_id=quota.workspace_id, provider__archivedAt__isnull=True,
        familyId=quota.familyId,
    ).exists():
        raise ValueError("quota_family_invalid")


@transaction.atomic
def configure_model_quota(workspace_id, actor_id, data):
    rule = (_Update if isinstance(data, dict) and "id" in data else _Create).model_validate(data)
    terms = rule.model_dump(by_alias=True, include=set(_Terms.model_fields), exclude_unset=True)
    if not terms:
        raise ValueError("quota_empty_update")

    users = get_user_model().objects
    actor = users.only("pk").filter(pk=actor_id).first()
    if (actor is None
            or not locked_workspace_membership_for(actor, workspace_id, allowed_roles=WORKSPACE_ADMIN_ROLES)
            or not users.select_for_update().filter(pk=actor_id, is_active=True).exists()):
        raise PermissionError("model_quota_forbidden")

    if isinstance(rule, _Update):
        quota = ModelQuota.objects.select_for_update().get(workspace_id=workspace_id, pk=rule.id)
    else:
        quota = _create(workspace_id, rule)
    _check_target(quota)
    for key, value in terms.items():
        setattr(quota, key, value)
    quota.full_clean()
    quota.save(update_fields=terms.keys() if isinstance(rule, _Update) else None)
    return quota.pk
