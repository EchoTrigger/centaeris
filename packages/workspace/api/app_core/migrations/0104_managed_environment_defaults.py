"""Change future allocations without rewriting a session's resource snapshot."""
from django.db import migrations, models

from app_core.environment_resources import managed_environment_resources


class Migration(migrations.Migration):
    dependencies = [("app_core", "0103_workspace_feature_access")]

    operations = [
        migrations.AlterField(
            model_name="workspace", name="execution_resources",
            field=models.JSONField(default=managed_environment_resources),
        ),
        migrations.AlterField(
            model_name="sessionenvironment", name="resource_defaults",
            field=models.JSONField(default=managed_environment_resources, editable=False),
        ),
        migrations.RunSQL("""
            WITH managed(resources) AS (VALUES ('{
                "cpuMilli": 2000, "memoryBytes": 8589934592,
                "workspaceBytes": 10737418240, "storageBytes": 10737418240
            }'::jsonb))
            UPDATE app_core_workspace AS w
            SET execution_resources = w.execution_resources || managed.resources,
                execution_settings_revision = w.execution_settings_revision + 1
            FROM managed
            WHERE NOT (w.execution_resources @> managed.resources)
        """, reverse_sql=migrations.RunSQL.noop),  # Older applications can read the same resource shape.
    ]
