from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('app_core', '0109_model_run_log_token_counts'),
    ]

    operations = [
        migrations.AddField(
            model_name='modelrunlog',
            name='admittedAt',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='modelrunlog',
            name='receiptDigest',
            field=models.CharField(blank=True, max_length=64, null=True),
        ),
        migrations.AddField(
            model_name='modelrunlog',
            name='userId',
            field=models.BigIntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='modelrunlog',
            name='workspaceId',
            field=models.CharField(blank=True, max_length=64, null=True),
        ),
        migrations.AddIndex(
            model_name='modelrunlog',
            index=models.Index(fields=['agentRunId'], name='model_log_agent_run'),
        ),
    ]
