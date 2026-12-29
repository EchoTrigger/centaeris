import app_core.models
import django.contrib.postgres.fields
import django.contrib.postgres.indexes
import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('app_core', '0110_model_usage_attribution'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='ModelQuota',
            fields=[
                ('id', models.CharField(default=app_core.models.new_model_quota_id, max_length=64, primary_key=True, serialize=False)),
                ('scope', models.CharField(max_length=8)),
                ('familyId', models.CharField(blank=True, max_length=64, null=True)),
                ('limit', models.PositiveBigIntegerField()),
                ('windowKind', models.CharField(max_length=8)),
                ('durationSeconds', models.PositiveIntegerField(blank=True, null=True)),
                ('anchorAt', models.DateTimeField(blank=True, null=True)),
                ('timeZone', models.CharField(default='UTC', max_length=64)),
                ('resetDay', models.PositiveSmallIntegerField(default=1)),
                ('resetMinute', models.PositiveSmallIntegerField(default=0)),
                ('validFrom', models.DateTimeField(blank=True, null=True)),
                ('validUntil', models.DateTimeField(blank=True, null=True)),
                ('temporaryLimit', models.PositiveBigIntegerField(blank=True, null=True)),
                ('temporaryFrom', models.DateTimeField(blank=True, null=True)),
                ('temporaryUntil', models.DateTimeField(blank=True, null=True)),
                ('enabled', models.BooleanField(default=True)),
            ],
        ),
        migrations.AddField(
            model_name='modelrunlog',
            name='estimatedTokens',
            field=models.BigIntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='modelrunlog',
            name='quotaCleanupAt',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='modelrunlog',
            name='requestFingerprint',
            field=models.CharField(blank=True, max_length=64, null=True),
        ),
        migrations.AddField(
            model_name='modelrunlog',
            name='sharedQuotaIds',
            field=django.contrib.postgres.fields.ArrayField(base_field=models.TextField(), blank=True, null=True, size=None),
        ),
        migrations.AddIndex(
            model_name='modelrunlog',
            index=models.Index(fields=['workspaceId', 'userId', 'admittedAt'], name='model_log_member_window'),
        ),
        migrations.AddIndex(
            model_name='modelrunlog',
            index=models.Index(fields=['workspaceId', 'admittedAt'], name='model_log_workspace_window'),
        ),
        migrations.AddIndex(
            model_name='modelrunlog',
            index=django.contrib.postgres.indexes.GinIndex(
                fields=['sharedQuotaIds'], condition=models.Q(sharedQuotaIds__gt=[]),
                name='model_log_shared_quotas',
            ),
        ),
        migrations.AddIndex(
            model_name='modelrunlog',
            index=models.Index(fields=['quotaCleanupAt', 'id'], condition=models.Q(quotaCleanupAt__isnull=False),
                               name='model_log_quota_cleanup'),
        ),
        migrations.AddField(
            model_name='modelquota',
            name='group',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.CASCADE, to='app_core.workspacegroup'),
        ),
        migrations.AddField(
            model_name='modelquota',
            name='user',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.CASCADE, to=settings.AUTH_USER_MODEL),
        ),
        migrations.AddField(
            model_name='modelquota',
            name='workspace',
            field=models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to='app_core.workspace'),
        ),
        migrations.AddConstraint(
            model_name='modelquota',
            constraint=models.CheckConstraint(condition=models.Q(models.Q(('group__isnull', False), ('scope__in', ('member', 'shared')), ('user__isnull', True)), models.Q(('group__isnull', True), ('scope', 'member'), ('user__isnull', False)), _connector='OR'), name='model_quota_target_valid'),
        ),
        migrations.AddConstraint(
            model_name='modelquota',
            constraint=models.CheckConstraint(condition=models.Q(models.Q(('durationSeconds__gt', 0), ('durationSeconds__isnull', False), ('resetDay', 1), ('resetMinute', 0), ('timeZone', 'UTC'), models.Q(models.Q(('anchorAt__isnull', True), ('windowKind', 'rolling')), models.Q(('anchorAt__isnull', False), ('windowKind', 'fixed')), _connector='OR')), models.Q(('anchorAt__isnull', True), ('durationSeconds__isnull', True), ('resetMinute__lt', 1440), models.Q(models.Q(('resetDay', 1), ('windowKind', 'day')), models.Q(('resetDay__range', (1, 7)), ('windowKind', 'week')), models.Q(('resetDay__range', (1, 31)), ('windowKind', 'month')), _connector='OR')), _connector='OR'), name='model_quota_window_valid'),
        ),
        migrations.AddConstraint(
            model_name='modelquota',
            constraint=models.CheckConstraint(condition=models.Q(('validFrom__isnull', True), ('validUntil__isnull', True), ('validUntil__gt', models.F('validFrom')), _connector='OR'), name='model_quota_interval_valid'),
        ),
        migrations.AddConstraint(
            model_name='modelquota',
            constraint=models.CheckConstraint(condition=models.Q(models.Q(('temporaryFrom__isnull', True), ('temporaryLimit__isnull', True), ('temporaryUntil__isnull', True)), models.Q(('temporaryFrom__isnull', False), ('temporaryLimit__isnull', False), ('temporaryUntil__gt', models.F('temporaryFrom')), ('temporaryUntil__isnull', False)), _connector='OR'), name='model_quota_temporary_valid'),
        ),
    ]
