"""Upgrade legacy material rankings without persisting plaintext or overwriting edits."""
import json
import os
from unittest.mock import patch

from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase, override_settings

from .credentials import decrypt_credential_secret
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
