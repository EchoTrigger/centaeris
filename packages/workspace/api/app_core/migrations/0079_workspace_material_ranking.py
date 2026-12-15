"""Import the deployment bindings once, before the first database-backed search."""
import os

from django.conf import settings
from django.db import migrations, models

from app_core.credentials import encrypt_credential_secret
from app_core.material_rerank_config import material_rerank_config


def import_bindings(apps, schema_editor):
    bindings = material_rerank_config(
        os.environ.get("MATERIAL_RERANK_CONFIG", ""), bm25=settings.MATERIAL_BM25_ENABLED,
    )
    alias = schema_editor.connection.alias
    workspaces = apps.get_model("app_core", "Workspace").objects.using(alias)
    providers = apps.get_model("app_core", "ModelProvider").objects.using(alias)
    rankings = apps.get_model("app_core", "WorkspaceMaterialRanking").objects.using(alias)
    for workspace_id, binding in bindings.items():
        provider = binding.credential_provider_id
        if not workspaces.filter(pk=workspace_id).exists() or (
            provider and not providers.filter(pk=provider, workspace_id=workspace_id).exists()
        ):
            raise RuntimeError("MATERIAL_RERANK_CONFIG references an unknown workspace or provider")
        rankings.create(
            workspace_id=workspace_id, enabled=True,
            providerId=binding.provider_id, model=binding.model,
            credentialProvider_id=provider,
            encryptedSecret=encrypt_credential_secret(binding.api_key) if binding.api_key else "",
        )


def require_empty(apps, schema_editor):
    ranking = apps.get_model("app_core", "WorkspaceMaterialRanking")
    if ranking.objects.using(schema_editor.connection.alias).exists():
        raise RuntimeError("Cannot remove saved workspace material rankings")


class Migration(migrations.Migration):
    dependencies = [("app_core", "0078_knowledge_segment_terms")]

    operations = [
        migrations.CreateModel(
            name="WorkspaceMaterialRanking",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("enabled", models.BooleanField(default=False)),
                ("providerId", models.CharField(blank=True, default="", max_length=128)),
                ("model", models.CharField(blank=True, default="", max_length=256)),
                ("encryptedSecret", models.TextField(blank=True, default="")),
                ("revision", models.PositiveBigIntegerField(default=1)),
                ("updatedAt", models.DateTimeField(auto_now=True)),
                ("credentialProvider", models.ForeignKey(
                    blank=True, null=True, on_delete=models.PROTECT, to="app_core.modelprovider",
                )),
                ("workspace", models.OneToOneField(on_delete=models.CASCADE, to="app_core.workspace")),
            ],
            options={"constraints": [
                models.CheckConstraint(
                    name="material_ranking_revision_positive",
                    condition=models.Q(revision__gt=0),
                ),
                models.CheckConstraint(
                    name="material_ranking_credential_source",
                    condition=(
                        models.Q(enabled=False, providerId="", model="", credentialProvider__isnull=True, encryptedSecret="")
                        | (~models.Q(providerId="") & ~models.Q(model="") & (
                            models.Q(credentialProvider__isnull=False, encryptedSecret="")
                            | (models.Q(credentialProvider__isnull=True) & ~models.Q(encryptedSecret=""))
                        ))
                    ),
                ),
            ]},
        ),
        migrations.RunPython(import_bindings, require_empty),
    ]
