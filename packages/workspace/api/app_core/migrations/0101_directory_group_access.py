"""Recheck directory membership and group-specific cutoffs at native dispatch."""
from importlib import import_module

from django.db import migrations
from django.db.migrations.exceptions import IrreversibleError


def protect_grants(apps, schema_editor):
    alias = schema_editor.connection.alias
    if (apps.get_model("app_core", "IdentityGroupRevocation").objects.using(alias).exists()
            or apps.get_model("app_core", "IdentityGroupRule").objects.using(alias).filter(
                directory_group__isnull=False,
            ).exists()):
        raise IrreversibleError("The previous view cannot enforce directory rules or group revocations.")


class Migration(migrations.Migration):
    dependencies = [("app_core", "0100_scim_directory")]

    operations = [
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
                WHERE (rule.directory_group_id IS NULL OR (verification.directory_verified AND EXISTS (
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
            reverse_sql=[
                "DROP VIEW public.app_core_effective_group_membership",
                import_module("app_core.migrations.0099_effective_group_membership").Migration.operations[0].sql,
            ],
        ),
        migrations.RunPython(migrations.RunPython.noop, protect_grants),
    ]
