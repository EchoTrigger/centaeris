from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("app_core", "0067_merge_agent_run_cleanup_and_artifact_storage"),
    ]

    operations = [
        migrations.AddField(
            model_name="runmaterialscope",
            name="shared_source_ids",
            field=models.JSONField(default=list),
        ),
    ]
