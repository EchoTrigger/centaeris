"""Freeze each match at its last proven verification boundary, without replaying any identity."""
import uuid
from collections import defaultdict
from importlib import import_module
from itertools import batched
from typing import Annotated, Literal

from django.conf import settings
from django.db import migrations, models
from django.db.migrations.exceptions import IrreversibleError
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator


# Freeze the pre-upgrade input contract. Later condition types must not expand it.
class _Condition(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)
    attribute: Annotated[str, Field(
        min_length=1, max_length=128, pattern=r"^[A-Za-z_][A-Za-z0-9_-]*(\.[A-Za-z_][A-Za-z0-9_-]*){0,7}$",
    )]
    operator: Literal["equals", "in", "contains", "exists"]
    values: list[Annotated[str, Field(min_length=1, max_length=256)]] | list[
        Annotated[int, Field(ge=-(2**53 - 1), le=2**53 - 1)]
    ] = Field(max_length=64)

    @model_validator(mode="after")
    def validate_values(self):
        if self.operator == "exists":
            valid = not self.values
        elif self.operator == "in":
            valid = self.values and len(set(self.values)) == len(self.values)
        else:
            valid = len(self.values) == 1
        if not valid or any(isinstance(v, str) and (not v.strip() or "\x00" in v) for v in self.values):
            raise ValueError("invalid values")
        return self


class _Conditions(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)
    match: Literal["all", "any"]
    conditions: list[_Condition] = Field(min_length=1, max_length=16)


def _name(group, provider, pk, names):
    label = f"{group} · {provider}"
    if len(label) > 100 or label in names:
        label = f"{label[:65]} · {pk.hex}"
        while label in names:
            label = f"{label[:65]} · {uuid.uuid5(pk, label).hex}"
    names.add(label)
    return label


def backfill(apps, schema_editor):
    # Stop writers before migration. One transaction holds the source records
    # stable through the authoritative rescan, NOT NULL checks and view swap.
    schema_editor.execute("""
        LOCK TABLE app_core_identityproviderregistration, app_core_identityproviderconfiguration,
            app_core_identitygroup, app_core_workspacegroup, app_core_workspacemembership,
            app_core_externalidentity, app_core_directorygroup, app_core_identitygrouprule,
            app_core_identitygroupverification, app_core_identitygroupmatch
        IN SHARE ROW EXCLUSIVE MODE NOWAIT
    """)
    alias = schema_editor.connection.alias
    Definition = apps.get_model("app_core", "IdentityGroupRuleDefinition")
    rules = apps.get_model("app_core", "IdentityGroupRule").objects.using(alias)
    configs = apps.get_model("app_core", "IdentityProviderConfiguration").objects.using(alias)
    providers = dict(configs.filter(active=True).values_list("provider_id", "configuration__displayName"))
    names = defaultdict(set)
    query = rules.select_related("target__group", "directory_group").order_by("pk")
    for batch in batched(query.iterator(chunk_size=500), 500):
        definitions = []
        for rule in batch:
            group = rule.target.group
            if group.kind != "custom":
                raise RuntimeError(f"identity_rule_invalid_target:{rule.pk}")
            if rule.directory_group_id:
                if rule.directory_group.connection_id != rule.provider_id or rule.conditions != {}:
                    raise RuntimeError(f"identity_rule_invalid_directory:{rule.pk}")
                rule.mode = "directory"
            else:
                try:
                    _Conditions.model_validate(rule.conditions)
                except ValidationError:
                    raise RuntimeError(f"identity_rule_invalid_conditions:{rule.pk}") from None
                rule.mode = "basic"
            rule.definition_id = rule.pk
            rule.version = 1
            title = _name(group.name or group.pk, providers.get(rule.provider_id) or rule.provider_id,
                          rule.pk, names[group.workspace_id])
            definitions.append(Definition(
                id=rule.pk, workspace_id=group.workspace_id, provider_id=rule.provider_id,
                name=title, published_name=title, state="active", version=1,
                draft={
                    "mode": rule.mode, "conditions": rule.conditions, "groupIds": [group.pk],
                    "directoryGroupId": str(rule.directory_group_id) if rule.directory_group_id else None,
                    "excludedUserIds": [],
                },
            ))
        Definition.objects.using(alias).bulk_create(
            definitions, update_conflicts=True, unique_fields=["id"],
            update_fields=["workspace", "provider", "name", "published_name", "draft"],
        )
        rules.bulk_update(batch, ["definition", "version", "mode"])

    # Validate ownership separately from freshness. Expired, disabled and
    # unconfigured sources keep their exact historical limits.
    matches = apps.get_model("app_core", "IdentityGroupMatch").objects.using(alias)
    invalid = matches.exclude(
        verification__membership__workspace_id=models.F("rule__definition__workspace_id"),
        verification__membership__user_id=models.F("verification__identity__user_id"),
        verification__identity__provider_id=models.F("rule__provider_id"),
        verification__revision__provider_id=models.F("rule__provider_id"),
    ).values_list("pk", flat=True).first()
    if invalid is not None:
        raise RuntimeError(f"identity_match_invalid_owner:{invalid}")

    schema_editor.execute("""
        UPDATE app_core_identitygroupmatch AS matched
        SET evidence_started_at = verification.started_at, source_revision = verification.revision_id,
            access_revision = verification.access_revision, valid_until = verification.expires_at
        FROM app_core_identitygroupverification AS verification
        WHERE verification.id = matched.verification_id
    """)
    schema_editor.execute("SET CONSTRAINTS ALL IMMEDIATE")


def protect_publications(apps, schema_editor):
    # An older writer can renew a frozen match and ignores exclusions.
    alias = schema_editor.connection.alias
    if apps.get_model("app_core", "IdentityGroupRuleDefinition").objects.using(alias).exists():
        raise IrreversibleError("The previous application cannot enforce published rule versions or frozen evidence.")


class Migration(migrations.Migration):
    dependencies = [
        ("app_core", "0115_chat_child"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="IdentityGroupRuleDefinition",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("name", models.CharField(max_length=100)),
                ("published_name", models.CharField(max_length=100, blank=True)),
                ("state", models.CharField(max_length=8, default="inactive")),
                ("draft", models.JSONField()),
                ("version", models.PositiveBigIntegerField(default=0)),
                ("published_at", models.DateTimeField(null=True)),
                ("revoked_at", models.DateTimeField(null=True)),
                ("deleted_at", models.DateTimeField(null=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("workspace", models.ForeignKey(on_delete=models.CASCADE, to="app_core.workspace")),
                ("provider", models.ForeignKey(on_delete=models.PROTECT, to="app_core.identityproviderregistration")),
            ],
            options={"constraints": [
                models.UniqueConstraint(
                    fields=["workspace", "name"], condition=models.Q(deleted_at__isnull=True),
                    name="identity_rule_name",
                ),
                models.CheckConstraint(
                    condition=models.Q(state="inactive")
                    | models.Q(state="active", version__gt=0, deleted_at__isnull=True),
                    name="identity_rule_state",
                ),
            ]},
        ),
        migrations.CreateModel(
            name="IdentityGroupRuleExclusion",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("definition", models.ForeignKey(on_delete=models.CASCADE, related_name="exclusions",
                                                to="app_core.identitygroupruledefinition")),
                ("user", models.ForeignKey(on_delete=models.CASCADE, to=settings.AUTH_USER_MODEL)),
            ],
            options={"constraints": [
                models.UniqueConstraint(fields=["definition", "user"], name="identity_rule_exclusion"),
            ]},
        ),
        migrations.AddField(
            model_name="identitygrouprule", name="definition",
            field=models.ForeignKey(null=True, on_delete=models.RESTRICT, related_name="rules",
                                    to="app_core.identitygroupruledefinition"),
        ),
        migrations.AddField(
            model_name="identitygrouprule", name="version",
            field=models.PositiveBigIntegerField(null=True),
        ),
        migrations.AddField(
            model_name="identitygrouprule", name="mode",
            field=models.CharField(null=True, max_length=9),
        ),
        migrations.AddField(
            model_name="identitygroupmatch", name="evidence_started_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="identitygroupmatch", name="source_revision",
            field=models.CharField(null=True, max_length=64),
        ),
        migrations.AddField(
            model_name="identitygroupmatch", name="access_revision",
            field=models.PositiveBigIntegerField(null=True),
        ),
        migrations.AddField(
            model_name="identitygroupmatch", name="valid_until",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="identitygrouprule", name="published_at", field=models.DateTimeField(null=True),
        ),
        migrations.RunPython(backfill, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="identitygrouprule", name="definition",
            field=models.ForeignKey(on_delete=models.RESTRICT, related_name="rules",
                                    to="app_core.identitygroupruledefinition"),
        ),
        migrations.AlterField(
            model_name="identitygrouprule", name="version",
            field=models.PositiveBigIntegerField(),
        ),
        migrations.AlterField(
            model_name="identitygrouprule", name="mode",
            field=models.CharField(max_length=9),
        ),
        migrations.AlterField(
            model_name="identitygroupmatch", name="evidence_started_at",
            field=models.DateTimeField(),
        ),
        migrations.AlterField(
            model_name="identitygroupmatch", name="source_revision",
            field=models.CharField(max_length=64),
        ),
        migrations.AlterField(
            model_name="identitygroupmatch", name="access_revision",
            field=models.PositiveBigIntegerField(),
        ),
        migrations.AlterField(
            model_name="identitygroupmatch", name="valid_until",
            field=models.DateTimeField(),
        ),
        migrations.RemoveConstraint(model_name="identitygrouprule", name="identity_rule_single_source"),
        migrations.AddConstraint(
            model_name="identitygrouprule",
            constraint=models.CheckConstraint(condition=models.Q(version__gt=0), name="identity_rule_version"),
        ),
        migrations.AddConstraint(
            model_name="identitygrouprule",
            constraint=models.CheckConstraint(
                condition=(
                    models.Q(mode="directory", directory_group__isnull=False, conditions={})
                    | (models.Q(mode="basic", directory_group__isnull=True, conditions__has_keys=["match", "conditions"])
                       & ~models.Q(conditions__has_any_keys=["expression", "policyVersion"]))
                    | (models.Q(mode="advanced", directory_group__isnull=True, conditions__policyVersion=1,
                                conditions__has_keys=["expression", "policyVersion"])
                       & ~models.Q(conditions__has_any_keys=["match", "conditions"]))
                ),
                name="identity_rule_mode",
            ),
        ),
        migrations.RunSQL(
            """
            CREATE OR REPLACE VIEW public.app_core_effective_group_membership AS
            WITH eligible AS NOT MATERIALIZED (
                SELECT member.id AS membership_id, member.workspace_id, target.group_id,
                       target.exclusive_set, GREATEST(verification.revoked_at, cutoff.revoked_at) AS revoked_at
                FROM public.app_core_identitygroupmatch AS matched
                JOIN public.app_core_identitygroupverification AS verification
                  ON verification.id = matched.verification_id AND verification.expires_at > statement_timestamp()
                JOIN public.app_core_workspacemembership AS member
                  ON member.id = verification.membership_id AND member.suspended_at IS NULL
                JOIN public.app_core_identitygrouprule AS rule ON rule.id = matched.rule_id
                JOIN public.app_core_identitygroupruledefinition AS definition
                  ON definition.id = rule.definition_id AND definition.workspace_id = member.workspace_id
                 AND definition.provider_id = rule.provider_id AND definition.version >= rule.version
                JOIN public.app_core_identitygroup AS target ON target.group_id = rule.target_id
                JOIN public.app_core_workspacegroup AS team
                  ON team.id = target.group_id AND team.workspace_id = member.workspace_id AND team.kind = 'custom'
                JOIN public.app_core_identityproviderregistration AS provider
                  ON provider.provider_id = rule.provider_id AND provider.enabled
                 AND provider.access_revision = verification.access_revision
                 AND provider.active_revision = verification.revision_id
                JOIN public.app_core_identityproviderrevision AS revision
                  ON revision.revision = verification.revision_id AND revision.provider_id = provider.provider_id
                JOIN public.app_core_externalidentity AS identity
                  ON identity.id = verification.identity_id AND identity.user_id = member.user_id
                 AND identity.provider_id = provider.provider_id AND identity.provider_fingerprint = provider.fingerprint
                LEFT JOIN public.app_core_identitygrouprevocation AS cutoff
                  ON cutoff.membership_id = member.id AND cutoff.provider_id = provider.provider_id
                 AND cutoff.group_id = target.group_id
                WHERE matched.valid_until > statement_timestamp()
                AND matched.source_revision = verification.revision_id
                AND matched.access_revision = verification.access_revision
                AND NOT EXISTS (
                    SELECT 1 FROM public.app_core_identitygroupruleexclusion AS exclusion
                    WHERE exclusion.definition_id = definition.id AND exclusion.user_id = member.user_id
                )
                AND (rule.directory_group_id IS NULL OR (verification.directory_verified AND EXISTS (
                    SELECT 1 FROM public.app_core_directorygroup AS team_directory
                    JOIN public.app_core_directoryconnection AS connection
                      ON connection.provider_id = team_directory.connection_id AND connection.managed
                    JOIN public.app_core_directorygroup_members AS edge
                      ON edge.directorygroup_id = team_directory.id
                    JOIN public.app_core_directoryuser AS person
                      ON person.id = edge.directoryuser_id AND person.connection_id = connection.provider_id
                     AND person.active AND person.deleted_at IS NULL
                    WHERE team_directory.id = rule.directory_group_id AND team_directory.deleted_at IS NULL
                      AND connection.provider_id = provider.provider_id
                      AND person.identity_id = identity.id AND person.linked_user_id = member.user_id
                )))
                AND NOT EXISTS (
                    SELECT 1 FROM public.app_core_identitygrouppause AS pause
                    WHERE pause.workspace_id = member.workspace_id AND pause.user_id = member.user_id
                )
            )
            SELECT member.id AS membership_id, member.workspace_id, team.id AS group_id,
                   NULL::timestamptz AS revoked_at
            FROM public.app_core_workspacegroup_members AS assigned
            JOIN public.app_core_workspacemembership AS member
              ON member.id = assigned.workspacemembership_id AND member.suspended_at IS NULL
            JOIN public.app_core_workspacegroup AS team
              ON team.id = assigned.workspacegroup_id AND team.workspace_id = member.workspace_id AND team.kind = 'custom'
            WHERE NOT EXISTS (
                SELECT 1 FROM public.app_core_identitygroup AS managed WHERE managed.group_id = team.id
            )
            UNION ALL
            SELECT current_match.membership_id, current_match.workspace_id, current_match.group_id,
                   current_match.revoked_at
            FROM eligible AS current_match
            WHERE current_match.exclusive_set = '' OR NOT EXISTS (
                SELECT 1 FROM eligible AS conflicting
                WHERE conflicting.membership_id = current_match.membership_id
                  AND conflicting.exclusive_set = current_match.exclusive_set
                  AND conflicting.group_id <> current_match.group_id
            )
            """,
            reverse_sql=import_module("app_core.migrations.0101_directory_group_access").Migration.operations[0].sql,
        ),
        migrations.RunPython(migrations.RunPython.noop, protect_publications),
    ]
