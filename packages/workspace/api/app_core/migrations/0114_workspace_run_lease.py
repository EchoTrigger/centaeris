from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("app_core", "0113_retire_agent_run_api")]

    operations = [
        migrations.AddField(
            model_name="agentrun",
            name="allocation_state",
            field=models.CharField(db_default="legacy", default="legacy", editable=False, max_length=16),
        ),
        migrations.AddField(
            model_name="agentrun",
            name="lease_token",
            field=models.UUIDField(editable=False, null=True),
        ),
        migrations.AddField(
            model_name="agentrun",
            name="lease_expires_at",
            field=models.DateTimeField(editable=False, null=True),
        ),
        migrations.AddConstraint(
            model_name="agentrun",
            constraint=models.CheckConstraint(
                condition=(
                    models.Q(allocation_state__in=["legacy", "neverAllocated"],
                             lease_token__isnull=True, lease_expires_at__isnull=True)
                    | models.Q(allocation_state="neverAllocated", status="running",
                               preAdmissionCancelledAt__isnull=True,
                               lease_token__isnull=False, lease_expires_at__isnull=False)
                ),
                name="agent_run_lease_valid",
            ),
        ),
    ]
