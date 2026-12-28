from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("app_core", "0102_retire_login_proofs")]

    # Existing sidebar visibility confers no permissions. Keep it until an
    # administrator explicitly saves a feature selection.
    operations = [
        migrations.CreateModel(
            name="WorkspaceFeaturePolicy",
            fields=[
                ("group", models.OneToOneField(
                    on_delete=models.CASCADE, primary_key=True, serialize=False, to="app_core.workspacegroup",
                )),
                ("items", models.JSONField(null=True)),
                ("revision", models.PositiveBigIntegerField(default=1)),
            ],
        ),
    ]
