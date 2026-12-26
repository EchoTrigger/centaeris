"""Upgrade existing audiences once, including families retained only for receipts."""

from importlib import import_module
from types import SimpleNamespace

from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase

from .migration_testing import isolated_migration_database


class WorkspaceModelAccessMigrationTests(TransactionTestCase):
    serialized_rollback = True
    previous = [("app_core", "0087_remove_installation_token")]
    current = [("app_core", "0089_workspace_model_access")]

    def test_preserves_families_and_routes_without_reopening_edited_access(self):
        with isolated_migration_database(self.previous) as database:
            alias = database.alias
            historical = MigrationExecutor(database).loader.project_state(self.previous).apps
            owner = historical.get_model("auth", "User").objects.using(alias).create(username="model-owner")
            spaces = historical.get_model("app_core", "Workspace").objects.using(alias)
            first = spaces.create(name="First", createdBy_id=owner.pk)
            second = spaces.create(name="Second", createdBy_id=owner.pk)
            providers = historical.get_model("app_core", "ModelProvider").objects.using(alias)
            local = providers.create(
                workspace_id=first.pk, displayName="Local", api="openai-responses", apiBase="https://models.invalid",
            )
            shared = providers.create(
                displayName="Shared", api="openai-responses", apiBase="https://shared.invalid",
            )
            models = historical.get_model("app_core", "ModelConfig").objects.using(alias)
            older = models.create(provider_id=local.pk, modelName="chat", enabled=False, isCurrent=False)
            live = models.create(provider_id=local.pk, familyId=older.familyId, revision=2, modelName="chat")
            archived = models.create(provider_id=local.pk, modelName="old", enabled=False, isCurrent=False)
            models.create(provider_id=shared.pk, modelName="shared")
            models.create(modelName="diagnostic")
            rankings = historical.get_model("app_core", "WorkspaceMaterialRanking").objects.using(alias)
            rankings.create(
                workspace_id=first.pk, providerId="typesafe.default", model="jev-1.14.0", enabled=True,
                encryptedSecret="opaque", revision=3,
            )
            rankings.create(
                workspace_id=second.pk, providerId="retired", model="old", enabled=True, encryptedSecret="other",
            )

            MigrationExecutor(database).migrate(self.current)
            state = MigrationExecutor(database).loader.project_state(self.current).apps
            policies = state.get_model("app_core", "WorkspaceModelAccess").objects.using(alias)
            events = state.get_model("app_core", "ModelAccessEvent").objects.using(alias)
            rankings = state.get_model("app_core", "WorkspaceMaterialRanking").objects.using(alias)
            self.assertCountEqual(list(policies.values_list("workspace_id", "family_id")), [
                (first.pk, live.familyId), (first.pk, archived.familyId),
            ])
            self.assertEqual(policies.filter(
                revision=1, chat_all_members=True, title_all_members=True,
            ).count(), 2)
            known = rankings.get(workspace_id=first.pk)
            self.assertTrue(known.enabled and known.all_members)
            self.assertEqual(known.revision, 3)
            self.assertEqual(known.endpoint, "https://api.typesafe.ai/v1/systemone")
            self.assertEqual(known.encryptedSecret, "opaque")
            unknown = rankings.get(workspace_id=second.pk)
            self.assertTrue(unknown.all_members)
            self.assertEqual(unknown.endpoint, "")
            self.assertEqual(events.filter(action="migrated", actor_id=None).count(), 4)
            everyone = {"allMembers": True, "groupIds": []}
            for event in events.all():
                expected = ({"ranking": everyone} if event.resource_type == "materialRanking"
                            else {"chat": everyone, "title": everyone})
                self.assertEqual(event.audience, expected)

            policies.filter(family_id=live.familyId).update(chat_all_members=False, revision=2)
            rankings.filter(pk=known.pk).update(all_members=False, revision=4)
            migration = import_module("app_core.migrations.0089_workspace_model_access")
            migration.preserve_workspace_audiences(state, SimpleNamespace(connection=database))
            self.assertEqual(events.count(), 4)
            self.assertFalse(policies.get(family_id=live.familyId, revision=2).chat_all_members)
            known = rankings.get(pk=known.pk, revision=4)
            self.assertFalse(known.all_members)
            self.assertEqual(known.endpoint, "https://api.typesafe.ai/v1/systemone")
