import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('app_core', '0090_workspace_global_material_ranking'),
    ]

    operations = [
        migrations.CreateModel(
            name='WorkspaceChatPolicy',
            fields=[
                ('group', models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, primary_key=True, serialize=False, to='app_core.workspacegroup')),
                ('revision', models.PositiveBigIntegerField()),
                ('priority', models.PositiveIntegerField(default=0)),
                ('allow_model_switch', models.BooleanField(null=True)),
                ('thinking_mode', models.CharField(max_length=64, null=True)),
                ('source_ids', models.JSONField(null=True)),
                ('model_config', models.ForeignKey(null=True, on_delete=django.db.models.deletion.PROTECT, to='app_core.modelconfig')),
            ],
            options={
                'constraints': [models.CheckConstraint(condition=models.Q(('revision__gt', 0)), name='chat_policy_revision_positive')],
            },
        ),
        migrations.CreateModel(
            name='WorkspaceChatPolicyEvent',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('group_id', models.CharField(max_length=64)),
                ('revision', models.PositiveBigIntegerField()),
                ('actor_id', models.CharField(max_length=64)),
                ('occurred_at', models.DateTimeField(auto_now_add=True)),
                ('policy', models.JSONField()),
                ('workspace', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to='app_core.workspace')),
            ],
            options={
                'constraints': [models.UniqueConstraint(fields=('workspace', 'group_id', 'revision'), name='chat_policy_event_unique')],
            },
        ),
    ]
