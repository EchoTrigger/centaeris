"""An upgrade must preserve both current assignments and issued-work cutoffs."""
from datetime import timedelta
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import patch

from django.db import IntegrityError, connection, transaction
from django.db.migrations.exceptions import IrreversibleError
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from django.utils import timezone

from .effective_groups import effective_group_ids
from .identity_contract import IdentitySource
from .migration_testing import isolated_migration_database
from .models import WorkspaceMembership


class IdentityRulePublicationMigrationTests(TransactionTestCase):
    serialized_rollback = True
    start = [("app_core", "0096_identity_group_eligibility")]
    old = [("app_core", "0115_chat_child")]
    current = [("app_core", "0116_identity_rule_publications")]

    def records(self, name):
        return self.apps.get_model("app_core", name).objects.using(self.db.alias)

    def advance(self, targets):
        executor = MigrationExecutor(self.db)
        executor.migrate(targets)
        self.apps = executor.loader.project_state(targets).apps

    def snapshot(self):
        with self.db.cursor() as cursor:
            cursor.execute("SELECT membership_id, group_id, revoked_at FROM app_core_effective_group_membership")
            return sorted(cursor.fetchall(), key=lambda row: tuple(map(str, row)))

    def group(self, name):
        return self.records("WorkspaceGroup").create(**self.common, name=name)

    def source(self, provider_id, revision):
        self.records("IdentityProviderRegistration").create(
            provider_id=provider_id, protocol="oidc", owner="database", fingerprint=provider_id * 4, access_revision=7,
        )
        self.records("IdentityProviderRevision").create(provider_id=provider_id, revision=revision)
        self.records("IdentityProviderConfiguration").create(
            provider_id=provider_id, revision_id=revision, configuration={"displayName": "Campus"},
        )

    def observe(self, member, subject, provider="campus", revision="r1", *, expired=False):
        identity = self.records("ExternalIdentity").create(
            user_id=member.user_id, provider_id=provider, provider_fingerprint=provider * 4, subject=subject,
        )
        return self.records("IdentityGroupVerification").create(
            membership_id=member.pk, identity_id=identity.pk, revision_id=revision, access_revision=7,
            started_at=self.now - timedelta(minutes=10), verified_at=self.now - timedelta(minutes=9),
            expires_at=self.now + timedelta(minutes=-2 if expired else 50),
        )

    def initial_data(self):
        self.now = timezone.now()
        users = self.apps.get_model("auth", "User").objects.using(self.db.alias)
        self.owner = users.create(username="owner")
        workspace = self.records("Workspace").create(name="Example", createdBy_id=self.owner.pk)
        self.common = {"workspace_id": workspace.pk, "createdBy_id": self.owner.pk}
        self.scope = workspace.pk
        self.member = self.records("WorkspaceMembership").create(
            workspace_id=self.scope, user_id=self.owner.pk, role="owner",
        )
        self.source("campus", "r1")
        self.source("second", "r2")
        self.role = self.group("Staff")
        self.manual = self.group("Manual")
        self.manual.members.add(self.member)
        self.target = self.records("IdentityGroup").create(group=self.role)
        self.conditions = {"match": "any", "conditions": [
            {"attribute": "user", "operator": "equals", "values": ["00000001"]},
            {"attribute": "year", "operator": "in", "values": [1, 2]},
        ]}
        self.rule = self.records("IdentityGroupRule").create(
            target=self.target, provider_id="campus", conditions=self.conditions,
        )
        self.verified = self.observe(self.member, "main")
        self.records("IdentityGroupMatch").create(verification=self.verified, rule=self.rule)
        for state in ("paused", "expired", "empty"):
            user = users.create(username=state)
            member = self.records("WorkspaceMembership").create(
                workspace_id=self.scope, user_id=user.pk, role="member",
            )
            evidence = self.observe(member, state, expired=state == "expired")
            if state != "empty":
                self.records("IdentityGroupMatch").create(verification=evidence, rule=self.rule)
            if state == "paused":
                self.records("IdentityGroupPause").create(workspace_id=self.scope, user_id=user.pk)
                self.role.members.add(member)
        library = self.records("Source").create(**self.common, name="Library", sourceType="fileTree", status="ready")
        self.grant = self.records("SourceGrant").create(
            **self.common, source=library, workspaceGroup_id=self.role.pk, accessLevel="read",
        )
        self.audience = self.records("SourceAudience").create(group=self.target, source=library)

    def directory_data(self):
        self.directory_target = self.records("IdentityGroup").create(group=self.group("Directory"))
        self.records("DirectoryConnection").create(provider_id="campus", managed=True)
        self.team = self.records("DirectoryGroup").create(connection_id="campus", display_name="People")
        person = self.records("DirectoryUser").create(
            connection_id="campus", user_name="person", linked_user_id=self.owner.pk, identity_id=self.verified.identity_id,
        )
        self.team.members.add(person)
        rule = self.records("IdentityGroupRule").create(
            target=self.directory_target, provider_id="campus", directory_group=self.team, conditions={},
        )
        self.records("IdentityGroupVerification").filter(pk=self.verified.pk).update(directory_verified=True)
        self.records("IdentityGroupMatch").create(verification_id=self.verified.pk, rule_id=rule.pk)
        self.directory_rule = rule.pk
        # A same-name replacement cannot take over a deleted directory group's rule.
        self.deleted = self.records("DirectoryGroup").create(
            connection_id="campus", display_name="Archived", deleted_at=self.now,
        )
        self.deleted.members.add(person)
        replacement = self.records("DirectoryGroup").create(connection_id="campus", display_name="Archived")
        replacement.members.add(person)
        old_rule = self.records("IdentityGroupRule").create(
            target_id=self.records("IdentityGroup").create(group=self.group("Archived")).pk,
            provider_id="campus", directory_group_id=self.deleted.pk, conditions={},
        )
        self.records("IdentityGroupMatch").create(verification_id=self.verified.pk, rule_id=old_rule.pk)
        self.deleted_rule = old_rule.pk
        self.records("IdentityGroupRevocation").create(
            membership_id=self.member.pk, provider_id="campus", group_id=self.role.pk, revoked_at=self.now,
        )

    def latest_data(self):
        other = self.observe(self.member, "other", "second", "r2")
        same = self.records("IdentityGroupRule").create(
            target_id=self.role.pk, provider_id="second", conditions=self.conditions,
        )
        self.records("IdentityGroupMatch").create(verification_id=other.pk, rule_id=same.pk)
        # Neither of the independently verified conflicting targets may grant access.
        for evidence, provider, label in ((self.verified, "campus", "A"), (other, "second", "B")):
            target = self.records("IdentityGroup").create(group=self.group(label * 160), exclusive_set="category")
            rule = self.records("IdentityGroupRule").create(
                target=target, provider_id=provider, conditions=self.conditions,
            )
            self.records("IdentityGroupMatch").create(verification_id=evidence.pk, rule_id=rule.pk)
        self.records("IdentityGroupVerification").filter(pk=other.pk).update(revoked_at=self.now)
        self.records("IdentityGroupVerification").filter(pk=self.verified.pk).update(
            expires_at=self.now + timedelta(minutes=13),
        )

    def check_publications(self, pairs, observations):
        definitions = self.records("IdentityGroupRuleDefinition")
        self.assertEqual(definitions.count(), self.records("IdentityGroupRule").count())
        self.assertFalse(definitions.exclude(state="active", version=1, published_at=None, revoked_at=None).exists())
        self.assertFalse(self.records("IdentityGroupRuleExclusion").exists())
        self.assertFalse(self.records("IdentityAuditEvent").exists())
        self.assertEqual(len(set(definitions.values_list("name", flat=True))), definitions.count())
        self.assertEqual(definitions.get(pk=self.rule.pk).draft, {
            "mode": "basic", "conditions": self.conditions, "groupIds": [self.role.pk],
            "directoryGroupId": None, "excludedUserIds": [],
        })
        self.assertEqual(definitions.get(pk=self.deleted_rule).draft["directoryGroupId"], str(self.deleted.pk))
        self.assertEqual(self.records("IdentityGroupRule").get(pk=self.deleted_rule).directory_group_id, self.deleted.pk)
        self.assertEqual(definitions.get(pk=self.directory_rule).draft, {
            "mode": "directory", "conditions": {}, "groupIds": [self.directory_target.pk],
            "directoryGroupId": str(self.team.pk), "excludedUserIds": [],
        })
        for row in self.records("IdentityGroupRule").all():
            self.assertEqual((row.definition_id, row.version, row.published_at), (row.pk, 1, None))
        self.assertEqual(self.records("SourceGrant").get().pk, self.grant.pk)
        self.assertEqual(self.records("SourceAudience").get().pk, self.audience.pk)
        self.assertEqual(self.records("IdentityGroupPause").count(), 1)
        self.assertEqual(self.records("IdentityGroupRevocation").get().revoked_at, self.now)
        self.assertEqual(list(self.records("IdentityGroupVerification").order_by("pk").values()), observations)
        matches = self.records("IdentityGroupMatch")
        self.assertCountEqual(matches.values_list("pk", "verification_id", "rule_id"), pairs)
        for row in matches.select_related("verification"):
            verification = row.verification
            self.assertEqual(
                (row.evidence_started_at, row.source_revision, row.access_revision, row.valid_until),
                (verification.started_at, verification.revision_id, verification.access_revision, verification.expires_at),
            )

    def check_access(self, original):
        self.assertEqual(self.snapshot(), original)
        sources = [
            SimpleNamespace(source=IdentitySource(pid, "Campus", "oidc", "database", pid * 4, rev,
                                                  frozenset({"user", "year"})))
            for pid, rev in (("campus", "r1"), ("second", "r2"))
        ]
        with patch("app_core.identity_groups.providers", return_value=sources):
            members = WorkspaceMembership.objects.filter(pk=self.member.pk)
            for issued_at in (None, self.now, self.now + timedelta(seconds=1)):
                expected = {group for _, group, cutoff in original
                            if issued_at is None or cutoff is None or issued_at > cutoff}
                self.assertSetEqual(set(effective_group_ids(self.scope, members, issued_at=issued_at)), expected)

    def test_upgrade_preserves_facts_cutoffs_and_both_access_paths(self):
        with isolated_migration_database(self.start, route_current_models=True) as self.db:
            self.apps = MigrationExecutor(self.db).loader.project_state(self.start).apps
            self.initial_data()
            self.advance([("app_core", "0099_effective_group_membership")])
            self.assertCountEqual(self.snapshot(), [
                (self.member.pk, self.manual.pk, None), (self.member.pk, self.role.pk, None),
            ])
            self.advance([("app_core", "0100_scim_directory")])
            self.directory_data()
            self.advance([("app_core", "0101_directory_group_access")])
            self.assertCountEqual(self.snapshot(), [
                (self.member.pk, self.manual.pk, None), (self.member.pk, self.role.pk, self.now),
                (self.member.pk, self.directory_target.pk, None),
            ])
            self.advance(self.old)
            self.latest_data()
            original = self.snapshot()
            self.assertCountEqual(original, [
                (self.member.pk, self.manual.pk, None), (self.member.pk, self.directory_target.pk, None),
                (self.member.pk, self.role.pk, self.now), (self.member.pk, self.role.pk, self.now),
            ])
            pairs = list(self.records("IdentityGroupMatch").values_list("pk", "verification_id", "rule_id"))
            observations = list(self.records("IdentityGroupVerification").order_by("pk").values())

            # Malformed legacy data stops the transaction without revealing input.
            bad = self.records("IdentityGroupRule").create(
                target_id=self.records("IdentityGroup").create(group=self.group("Invalid")).pk, provider_id="campus",
                conditions={"match": "all", "conditions": [
                    {"attribute": "user", "operator": "unknown", "values": ["private-marker"]},
                ]},
            )
            with self.assertRaises(RuntimeError) as failure:
                self.advance(self.current)
            self.assertEqual(str(failure.exception), f"identity_rule_invalid_conditions:{bad.pk}")
            self.assertEqual(self.snapshot(), original)
            bad.delete(using=self.db.alias)
            self.advance(self.current)
            self.check_publications(pairs, observations)
            self.check_access(original)
            # A cutover rescan must take the latest evidence, including an earlier
            # deadline, and never recreate a match removed since the first pass.
            self.records("IdentityGroupVerification").filter(pk=self.verified.pk).update(
                started_at=self.now, expires_at=self.now + timedelta(minutes=11),
            )
            self.records("IdentityGroupMatch").filter(verification__expires_at__lt=self.now).delete()
            pairs = list(self.records("IdentityGroupMatch").values_list("pk", "verification_id", "rule_id"))
            observations = list(self.records("IdentityGroupVerification").order_by("pk").values())
            with self.db.schema_editor() as editor:
                import_module("app_core.migrations.0116_identity_rule_publications").backfill(self.apps, editor)
            self.check_publications(pairs, observations)
            self.check_access(original)

            # A frozen match may expire before the shared verification.
            self.records("IdentityGroupRuleDefinition").filter(pk=self.directory_rule).update(
                state="inactive", deleted_at=self.now,
            )
            self.check_access(original)
            self.records("IdentityGroupMatch").filter(rule_id=self.directory_rule).update(valid_until=self.now)
            self.check_access([entry for entry in original if entry[1] != self.directory_target.pk])
            for row in self.records("IdentityGroupRule").filter(target_id=self.role.pk):
                self.records("IdentityGroupRuleExclusion").create(definition_id=row.definition_id, user_id=self.owner.pk)
            self.check_access([(self.member.pk, self.manual.pk, None)])
            with self.assertRaises(IntegrityError), transaction.atomic(using=self.db.alias):
                self.records("IdentityGroupRule").filter(pk=self.rule.pk).update(mode="advanced")
            with self.assertRaises(IrreversibleError):
                self.advance(self.old)
            self.check_access([(self.member.pk, self.manual.pk, None)])

            retained = {
                name: list(self.records(name).order_by("pk").values())
                for name in (
                    "IdentityGroupRuleDefinition", "IdentityGroupRule", "IdentityGroupRuleExclusion",
                    "IdentityGroupVerification", "IdentityGroupMatch", "IdentityGroupRevocation",
                )
            }
            merged = [("app_core", "0118_merge_chat_retry_identity_rules")]
            self.advance(merged)
            for name, rows in retained.items():
                self.assertEqual(list(self.records(name).order_by("pk").values()), rows, name)
            self.check_access([(self.member.pk, self.manual.pk, None)])
            self.assertFalse(self.records("ChatChild").filter(rejected_attempt_id__isnull=False).exists())
            self.assertEqual(MigrationExecutor(self.db).migration_plan(merged), [])
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1 FROM pg_database WHERE datname = %s", [self.db.alias])
            self.assertIsNone(cursor.fetchone())
