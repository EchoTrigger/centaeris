"""Retain completed rule operations without storing rule content or confirmation tokens."""
from django.conf import settings
from django.db import migrations, models
from django.db.migrations.exceptions import IrreversibleError


def guard_receipts(apps, schema_editor):
    if apps.get_model("app_core", "IdentityGroupRuleReceipt").objects.using(schema_editor.connection.alias).exists():
        raise IrreversibleError("Cannot discard committed identity group rule requests.")


class Migration(migrations.Migration):
    dependencies = [
        ("app_core", "0116_identity_rule_publications"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="IdentityGroupRuleReceipt",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("request_id", models.UUIDField()),
                ("action", models.CharField(max_length=32)),
                ("request_digest", models.CharField(max_length=64)),
                ("rule_id", models.UUIDField(null=True)),
                ("revision", models.CharField(max_length=64)),
                ("impact", models.JSONField(null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("actor", models.ForeignKey(on_delete=models.CASCADE, to=settings.AUTH_USER_MODEL)),
                ("workspace", models.ForeignKey(on_delete=models.CASCADE, to="app_core.workspace")),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(fields=("workspace", "actor", "request_id"), name="identity_rule_request"),
                ],
            },
        ),
        migrations.RunPython(migrations.RunPython.noop, guard_receipts),
    ]
