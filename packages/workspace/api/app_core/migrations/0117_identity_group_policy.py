"""Give each existing mapping its own editable rule without replaying identity data."""
import re
import uuid

from django.conf import settings
from django.db import migrations, models


def group_rules(apps, schema_editor):
    alias = schema_editor.connection.alias
    policies = apps.get_model("app_core", "IdentityGroupPolicy").objects.using(alias)
    mappings = apps.get_model("app_core", "IdentityGroupRule").objects.using(alias)
    for row in mappings.select_related("target__group").iterator():
        group = row.target.group
        policies.create(
            id=row.pk, workspace_id=group.workspace_id,
            name=re.sub(r"[\x00-\x1f]", " ", f"{row.provider_id} · {group.name}")[:100],
            conditions=row.conditions, enabled=True,
        )
    mappings.update(policy_id=models.F("id"))


class Migration(migrations.Migration):
    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("app_core", "0116_chat_child_retry_attempt"),
    ]

    operations = [
        migrations.CreateModel(
            name="IdentityGroupPolicy",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, primary_key=True, editable=False, serialize=False)),
                ("name", models.CharField(max_length=100)),
                ("enabled", models.BooleanField(default=False)),
                ("conditions", models.JSONField()),
                ("workspace", models.ForeignKey(on_delete=models.CASCADE, to="app_core.workspace")),
                ("excluded_users", models.ManyToManyField(blank=True, related_name="+", to=settings.AUTH_USER_MODEL)),
            ],
        ),
        migrations.AddField(
            model_name="identitygrouprule", name="policy",
            field=models.ForeignKey(null=True, on_delete=models.CASCADE, related_name="rules",
                                    to="app_core.identitygrouppolicy"),
        ),
        migrations.RunPython(group_rules),
    ]
