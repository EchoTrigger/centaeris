from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("app_core", "0065_self_deliverable_receipts")]

    operations = [
        migrations.AddField(
            model_name="agentrunapioperation",
            name="nextCleanupAt",
            field=models.DateTimeField(null=True, blank=True),
        ),
    ]
