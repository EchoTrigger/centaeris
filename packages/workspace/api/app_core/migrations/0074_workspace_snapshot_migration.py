import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("app_core", "0073_session_observation_index")]

    operations = [
        migrations.CreateModel(
            name="WorkspaceSnapshotMigration",
            fields=[
                ("source", models.OneToOneField(on_delete=django.db.models.deletion.PROTECT,
                    primary_key=True, related_name="convertedSnapshot", serialize=False,
                    to="app_core.workspacesnapshotobject")),
                ("archive", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT,
                    related_name="legacySnapshotSources", to="app_core.workspacesnapshotobject")),
                ("sourceSizeBytes", models.PositiveBigIntegerField()),
                ("archiveSizeBytes", models.PositiveBigIntegerField()),
                ("expandedSizeBytes", models.PositiveBigIntegerField()),
                ("fileCount", models.PositiveIntegerField()),
            ],
        ),
    ]
