"""Upgrade legacy material rankings without persisting plaintext or overwriting edits."""
import json
import os
from types import SimpleNamespace
from unittest.mock import patch

from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from .credentials import decrypt_credential_secret
from .material_rerank import enabled
from .migration_testing import isolated_migration_database


@override_settings(MATERIAL_BM25_ENABLED=True)
class MaterialRankingMigrationTests(TransactionTestCase):
    serialized_rollback = True

    previous = [("app_core", "0078_knowledge_segment_terms")]
    current = [("app_core", "0079_workspace_material_ranking")]

    def test_upgrade_imports_once_and_rejects_mismatched_workspace(self):
        with isolated_migration_database(self.previous) as database:
            alias = database.alias
            old = MigrationExecutor(database).loader.project_state(self.previous).apps
            user = old.get_model("auth", "User").objects.using(alias).create(username="ranking-migration")
            workspaces = old.get_model("app_core", "Workspace").objects.using(alias)
            first = workspaces.create(name="Dedicated", createdBy_id=user.pk)
            second = workspaces.create(name="Linked", createdBy_id=user.pk)
            workspaces.create(name="Default", createdBy_id=user.pk)
            provider = old.get_model("app_core", "ModelProvider").objects.using(alias).create(
                workspace_id=second.pk, displayName="Linked provider", template_id="command_code_goat",
                api="openai-completions", apiBase="https://api.commandcode.ai/provider/v1",
            )
            dedicated = {"providerId": "typesafe.default", "model": "jev-1.14.0", "apiKey": "sample-secret"}
            linked = {"providerId": "command-code-goat.default", "model": "typesafe/jev-1.14.0",
                      "credentialProviderId": provider.pk}

            def migrate(config):
                with patch.dict(os.environ, MATERIAL_RERANK_CONFIG=json.dumps(config)):
                    MigrationExecutor(database).migrate(self.current)

            with self.assertRaisesRegex(RuntimeError, "unknown workspace or provider"):
                migrate({second.pk: dedicated, first.pk: linked})
            self.assertNotIn(self.current[0], MigrationExecutor(database).loader.applied_migrations)
            migrate({first.pk: dedicated, second.pk: linked})
            current = MigrationExecutor(database).loader.project_state(self.current).apps
            rankings = current.get_model("app_core", "WorkspaceMaterialRanking").objects.using(alias)
            self.assertEqual(rankings.count(), 2)
            saved = rankings.get(workspace_id=first.pk)
            self.assertTrue(saved.enabled)
            self.assertEqual(saved.revision, 1)
            self.assertIsNone(saved.credentialProvider_id)
            self.assertNotIn("sample-secret", saved.encryptedSecret)
            self.assertEqual(decrypt_credential_secret(saved.encryptedSecret), "sample-secret")
            shared = rankings.get(workspace_id=second.pk)
            self.assertEqual(shared.credentialProvider_id, provider.pk)
            self.assertEqual(shared.encryptedSecret, "")
            rankings.filter(pk=saved.pk).update(enabled=False, revision=2)
            migrate({first.pk: dedicated})
            self.assertFalse(rankings.get(pk=saved.pk).enabled)
            with self.assertRaisesRegex(RuntimeError, "Cannot remove saved"):
                MigrationExecutor(database).migrate(self.previous)


class WorkspaceGlobalRankingMigrationTests(TransactionTestCase):
    serialized_rollback = True
    previous = [("app_core", "0089_workspace_model_access")]
    current = [("app_core", "0090_workspace_global_material_ranking")]

    def test_workspace_switch_replaces_ranking_groups_without_changing_other_permissions(self):
        with isolated_migration_database(self.previous, route_current_models=True) as database:
            alias = database.alias
            old = MigrationExecutor(database).loader.project_state(self.previous).apps
            user = old.get_model("auth", "User").objects.using(alias).create(username="ranking-member")
            spaces = old.get_model("app_core", "Workspace").objects.using(alias)
            space = spaces.create(name="Enabled", createdBy_id=user.pk)
            inactive = spaces.create(name="Disabled", createdBy_id=user.pk)
            member = old.get_model("app_core", "WorkspaceMembership").objects.using(alias).create(
                workspace_id=space.pk, user_id=user.pk, role="member",
            )
            groups = old.get_model("app_core", "WorkspaceGroup").objects.using(alias)
            readers = groups.create(workspace_id=space.pk, name="Readers", createdBy_id=user.pk)
            readers.members.add(member)
            editors = groups.create(workspace_id=space.pk, name="Editors", createdBy_id=user.pk)
            providers = old.get_model("app_core", "ModelProvider").objects.using(alias)
            provider = providers.create(
                workspace_id=space.pk, displayName="Writer", api="openai-responses", apiBase="https://model.invalid",
            )
            model = old.get_model("app_core", "ModelConfig").objects.using(alias).create(
                provider_id=provider.pk, modelName="chat",
            )
            policy = old.get_model("app_core", "WorkspaceModelAccess").objects.using(alias).create(
                workspace_id=space.pk, family_id=model.familyId, revision=4,
                chat_all_members=False, title_all_members=False,
            )
            policy.chat_groups.add(readers)
            policy.title_groups.add(editors)
            rankings = old.get_model("app_core", "WorkspaceMaterialRanking").objects.using(alias)
            restricted = rankings.create(
                workspace_id=space.pk, enabled=True, revision=5, all_members=False,
                providerId="typesafe.default", model="jev-1.14.0",
                endpoint="https://api.typesafe.ai/v1/systemone", encryptedSecret="opaque",
            )
            restricted.groups.add(editors)
            linked = providers.create(
                workspace_id=inactive.pk, displayName="Linked", api="openai-completions",
                apiBase="https://api.commandcode.ai/provider/v1", template_id="command_code_goat",
            )
            rankings.create(
                workspace_id=inactive.pk, enabled=False, revision=3, all_members=False,
                providerId="command-code-goat.default", model="typesafe/jev-1.14.0",
                endpoint="https://api.commandcode.ai/provider/v1/systemone", credentialProvider_id=linked.pk,
            )
            fields = ("id", "workspace_id", "enabled", "revision", "providerId", "model", "endpoint",
                      "credentialProvider_id", "encryptedSecret", "updatedAt")
            before = list(rankings.order_by("id").values(*fields))
            events = old.get_model("app_core", "ModelAccessEvent").objects.using(alias)
            events.create(
                workspace_id=space.pk, resource_type="materialRanking", resource_id=space.pk,
                revision=5, actor_id=str(user.pk), action="updated",
                audience={"ranking": {"allMembers": False, "groupIds": [editors.pk]}},
            )
            history = list(events.values())
            removed_table = restricted.groups.through._meta.db_table

            MigrationExecutor(database).migrate(self.current)
            state = MigrationExecutor(database).loader.project_state(self.current).apps
            migrated = state.get_model("app_core", "WorkspaceMaterialRanking").objects.using(alias)
            self.assertEqual(list(migrated.order_by("id").values()), before)
            self.assertNotIn(removed_table, database.introspection.table_names())
            self.assertEqual(list(state.get_model("app_core", "ModelAccessEvent").objects.using(alias).values()), history)
            policy.refresh_from_db()
            self.assertEqual((policy.revision, policy.chat_all_members, policy.title_all_members), (4, False, False))
            self.assertEqual(list(policy.chat_groups.values_list("id", flat=True)), [readers.pk])
            self.assertEqual(list(policy.title_groups.values_list("id", flat=True)), [editors.pk])
            MigrationExecutor(database).migrate([("app_core", "0099_effective_group_membership")])
            run = SimpleNamespace(workspace_id=space.pk, user_id=user.pk, membership_ref=member.pk,
                                  modelConfig_id=model.pk, createdAt=timezone.now())
            self.assertTrue(enabled(run))
            readers.members.remove(member)
            self.assertFalse(enabled(run))
