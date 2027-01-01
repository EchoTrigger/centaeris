"""The receipts migration leaves previously published rules and drafts intact."""
from uuid import uuid4

from django.db import IntegrityError, connection, transaction
from django.db.migrations.exceptions import IrreversibleError
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from django.utils import timezone

from .migration_testing import isolated_migration_database


class RuleReceiptMigrationTests(TransactionTestCase):
    serialized_rollback = True
    publications = [("app_core", "0116_identity_rule_publications")]
    receipts = [("app_core", "0117_identity_group_rule_receipt")]
    retry_rules = [("app_core", "0118_merge_chat_retry_identity_rules")]
    merged = [("app_core", "0119_merge_identity_rule_receipts")]
    versioned = [("app_core", "0120_identity_rule_result_version")]

    def test_preserves_published_rules_and_scopes_receipts_to_actor_and_workspace(self):
        self.check_upgrade(self.publications, self.receipts)

    def test_adds_receipts_to_rules_with_chat_retries(self):
        self.check_upgrade(self.retry_rules, self.merged)

    def check_upgrade(self, previous, target_schema):
        with isolated_migration_database(previous) as db:
            apps = MigrationExecutor(db).loader.project_state(previous).apps

            def records(name):
                return apps.get_model("app_core", name).objects.using(db.alias)

            users = apps.get_model("auth", "User").objects.using(db.alias)
            owner = users.create(username="owner")
            admin = users.create(username="admin")
            workspace = records("Workspace").create(name="Existing", createdBy_id=owner.pk)
            other = records("Workspace").create(name="Other", createdBy_id=owner.pk)
            group = records("WorkspaceGroup").create(workspace=workspace, createdBy_id=owner.pk, name="Staff")
            target = records("IdentityGroup").create(group=group, exclusive_set="type")
            provider = records("IdentityProviderRegistration").create(
                provider_id="campus", protocol="cas", owner="deployment", fingerprint="a" * 64,
            )
            draft = {
                "mode": "advanced", "directoryGroupId": None,
                "conditions": {"expression": 'size(attributes["user"]) <= 8', "policyVersion": 1},
                "groupIds": [group.pk], "excludedUserIds": [],
            }
            published = timezone.now()
            definition = records("IdentityGroupRuleDefinition").create(
                workspace=workspace, provider=provider, name="Candidate", published_name="Previous",
                draft=draft, state="inactive", version=2, published_at=published,
            )
            execution = records("IdentityGroupRule").create(
                definition=definition, version=2, provider=provider, target=target, mode="basic",
                conditions={"match": "all", "conditions": [{"attribute": "user", "operator": "exists", "values": []}]},
                published_at=published,
            )
            apps = MigrationExecutor(db).migrate(target_schema).apps
            self.assertEqual(records("IdentityGroupRuleDefinition").get(pk=definition.pk).draft, draft)
            rule = records("IdentityGroupRule").get(pk=execution.pk, definition_id=definition.pk)
            self.assertEqual(rule.conditions, execution.conditions)
            self.assertEqual((rule.version, rule.target.exclusive_set), (2, "type"))
            receipts = records("IdentityGroupRuleReceipt")
            self.assertFalse(receipts.exists())
            data = {
                "workspace_id": workspace.pk, "actor_id": owner.pk, "request_id": uuid4(),
                "action": "create", "request_digest": "b" * 64, "revision": "c" * 64, "rule_id": definition.pk,
            }
            receipts.create(**data)
            with self.assertRaises(IntegrityError), transaction.atomic(using=db.alias):
                receipts.create(**{**data, "action": "activate"})
            counts = {"added": 0, "retained": 0, "removed": 1, "pending": 0}
            impact = {
                **counts, "members": 1, "assignments": 1, "conflicts": 0, "resolved": 0, "independent": 0,
                "groups": [{"groupId": group.pk, **counts}],
            }
            receipts.create(**{**data, "actor_id": admin.pk, "action": "revoke", "impact": impact})
            receipts.create(**{**data, "workspace_id": other.pk})
            if target_schema == self.receipts:
                with self.assertRaises(IrreversibleError):
                    MigrationExecutor(db).migrate(self.publications)
            self.assertEqual(receipts.count(), 3)

            saved = list(receipts.order_by("pk").values())
            apps = MigrationExecutor(db).migrate(self.merged).apps
            self.assertEqual(list(records("IdentityGroupRuleReceipt").order_by("pk").values()), saved)
            self.assertEqual(records("IdentityGroupRuleDefinition").get(pk=definition.pk).draft, draft)
            self.assertEqual(records("IdentityGroupRule").get(pk=execution.pk).conditions, execution.conditions)
            self.assertFalse(records("ChatChild").filter(rejected_attempt_id__isnull=False).exists())
            executor = MigrationExecutor(db)
            self.assertEqual(len(executor.loader.graph.leaf_nodes("app_core")), 1)
            self.assertEqual(executor.migration_plan(self.merged), [])

            apps = executor.migrate(self.versioned).apps
            receipts = records("IdentityGroupRuleReceipt")
            self.assertEqual(list(receipts.order_by("pk").values()), [{**row, "result_version": 1} for row in saved])
            self.assertEqual(MigrationExecutor(db).migration_plan(self.versioned), [])
            new = receipts.create(**{**data, "request_id": uuid4()})
            self.assertEqual(new.result_version, 2)
            with self.assertRaises(IntegrityError), transaction.atomic(using=db.alias):
                receipts.filter(pk=new.pk).update(result_version=3)
            with self.assertRaises(IrreversibleError):
                MigrationExecutor(db).migrate(self.merged)
            self.assertEqual(receipts.count(), 4)
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1 FROM pg_database WHERE datname = %s", [db.alias])
            self.assertIsNone(cursor.fetchone())
