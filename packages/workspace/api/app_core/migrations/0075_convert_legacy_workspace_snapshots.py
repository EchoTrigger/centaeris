from django.db import migrations

from app_core.migrations._legacy_workspace_snapshots import convert_legacy_workspace_snapshots


class Migration(migrations.Migration):
    atomic = False
    dependencies = [("app_core", "0074_workspace_snapshot_migration")]
    operations = [migrations.RunPython(convert_legacy_workspace_snapshots, atomic=False)]
