"""Historical upgrades preserve links without applying stale manual grants."""
from datetime import timedelta

from django.db.migrations.exceptions import IrreversibleError
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from django.utils import timezone

from .migration_testing import isolated_migration_database


class EffectiveGroupUpgradeTests(TransactionTestCase):
    serialized_rollback = True

    def test_view_preserves_stored_links_but_ignores_managed_manual_members(self):
        previous = [("app_core", "0097_federated_sign_in_exchange"), ("app_core", "0093_chat_source_switch")]
        current = [("app_core", "0099_effective_group_membership")]
        with isolated_migration_database(previous) as db:
            executor = MigrationExecutor(db)
            apps = executor.loader.project_state(previous).apps

            def records(name):
                return apps.get_model("app_core", name).objects.using(db.alias)

            owner = apps.get_model("auth", "User").objects.using(db.alias).create(username="owner")
            workspace = records("Workspace").create(name="Existing", createdBy_id=owner.pk)
            member = records("WorkspaceMembership").create(workspace=workspace, user_id=owner.pk, role="owner")
            groups = records("WorkspaceGroup")
            manual, managed = [
                groups.create(workspace=workspace, createdBy_id=owner.pk, name=name)
                for name in ("project", "staff")
            ]
            for group in (manual, managed):
                group.members.add(member)
            records("IdentityGroup").create(group=managed)
            provider = records("IdentityProviderRegistration").create(
                provider_id="campus", protocol="cas", owner="database", fingerprint="a" * 64)
            revision = records("IdentityProviderRevision").create(provider=provider, revision="b" * 64)
            records("IdentityProviderConfiguration").create(provider=provider, revision=revision, configuration={})
            refs = []
            for label in ("original", "reinvited"):
                user = apps.get_model("auth", "User").objects.using(db.alias).create(username=label)
                identity = records("ExternalIdentity").create(
                    user_id=user.pk, provider_id="campus", subject=label, provider_fingerprint=provider.fingerprint)
                original = records("WorkspaceMembership").create(user_id=user.pk, workspace=workspace)
                records("IdentityAuditEvent").create(
                    action="account_provisioned", outcome="success", provider_id="campus",
                    identity_id=identity.pk, user_id=user.pk, workspace_id=workspace.pk)
                if label == "reinvited":
                    original.delete(using=db.alias)
                    original = records("WorkspaceMembership").create(user_id=user.pk, workspace=workspace)
                refs.append((original.pk, identity.pk if label == "original" else ""))
            executor.migrate(current)
            apps = executor.loader.project_state(current).apps
            for pk, expected in refs:
                self.assertEqual(records("WorkspaceMembership").get(pk=pk).provisioned_by, expected)
            self.assertEqual(records("IdentityProviderRegistration").get(pk="campus").active_revision, revision.pk)
            with db.cursor() as cursor:
                cursor.execute("SELECT workspace_id, membership_id, group_id FROM app_core_effective_group_membership")
                self.assertEqual(cursor.fetchall(), [(workspace.pk, member.pk, manual.pk)])
            self.assertEqual(managed.members.get().pk, member.pk)

            # A verified profile and an independent manual grant already exist before the cutoff table.
            now = timezone.now()
            original_pk, identity_pk = refs[0]
            verification = records("IdentityGroupVerification").create(
                membership_id=original_pk, identity_id=identity_pk, revision_id=revision.pk,
                access_revision=provider.access_revision, started_at=now, verified_at=now,
                expires_at=now + timedelta(hours=1), revoked_at=now - timedelta(seconds=1),
            )
            rule = records("IdentityGroupRule").create(
                provider_id=provider.pk, target_id=managed.pk,
                conditions={"match": "all", "conditions": [{"attribute": "role", "operator": "exists", "values": []}]},
            )
            records("IdentityGroupMatch").create(verification=verification, rule=rule)

            def check_view(cutoff):
                with db.cursor() as cursor:
                    cursor.execute("SELECT membership_id, group_id, revoked_at FROM app_core_effective_group_membership")
                    expected = [(member.pk, manual.pk, None), (original_pk, managed.pk, cutoff)]
                    self.assertCountEqual(cursor.fetchall(), expected)

            check_view(verification.revoked_at)
            target = [("app_core", "0101_directory_group_access")]
            apps = MigrationExecutor(db).migrate(target).apps
            check_view(verification.revoked_at)
            records("IdentityGroupRevocation").create(
                provider_id=provider.pk, membership_id=original_pk, group_id=managed.pk, revoked_at=now,
            )
            MigrationExecutor(db).migrate(target)
            check_view(now)
            with self.assertRaises(IrreversibleError):
                MigrationExecutor(db).migrate(current)
            check_view(now)
