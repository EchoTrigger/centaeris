from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("app_core", "0114_workspace_run_lease")]

    operations = [
        migrations.CreateModel(
            name="ChatChild",
            fields=[
                ("id", models.CharField(max_length=64, primary_key=True, serialize=False)),
                ("call_id", models.CharField(max_length=192)),
                ("agent_id", models.CharField(max_length=64)),
                ("prompt", models.TextField()),
                ("description", models.TextField()),
                ("route_digest", models.CharField(max_length=64)),
                ("status", models.CharField(default="queued", max_length=16)),
                ("lease_token", models.UUIDField(null=True)),
                ("lease_expires_at", models.DateTimeField(null=True)),
                ("attempt_id", models.CharField(max_length=64, null=True, unique=True)),
                ("result", models.TextField(default="")),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("parent", models.ForeignKey(on_delete=models.CASCADE, to="app_core.agentrun")),
            ],
            options={
                "constraints": [models.UniqueConstraint(fields=["parent", "call_id"], name="chat_child_once")],
                "indexes": [models.Index(fields=["status", "created_at"],
                                         condition=models.Q(status__in=["queued", "running"]),
                                         name="chat_child_active")],
            },
        ),
    ]
