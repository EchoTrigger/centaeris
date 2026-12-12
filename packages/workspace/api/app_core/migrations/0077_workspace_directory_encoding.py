from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("app_core", "0076_remove_workspace_file_objects")]

    operations = [
        migrations.RemoveConstraint(model_name="session", name="session_workspace_encoding_valid"),
        migrations.AddConstraint(model_name="session", constraint=models.CheckConstraint(
            condition=((models.Q(workspaceSnapshotEncoding__in=["frameV1", "tarZstdV1", "directoryV1"])
                        | models.Q(workspaceSnapshotEncoding="fileManifestV1", purgedAt__isnull=False))
                & (models.Q(workspaceSnapshotEncoding="frameV1") | models.Q(workspaceSnapshotSizeBytes__gt=0))),
            name="session_workspace_encoding_valid")),
    ]
