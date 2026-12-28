from django.db import migrations, models
import django.db.models.deletion


def recover_admissions(apps, schema_editor):
    db = schema_editor.connection.alias
    memberships = apps.get_model("app_core", "WorkspaceMembership").objects.using(db)
    identities = apps.get_model("app_core", "ExternalIdentity").objects.using(db)
    events = apps.get_model("app_core", "IdentityAuditEvent").objects.using(db)
    # The admission event was committed with the original membership. A later
    # re-invitation belongs to its administrator and must not inherit this origin.
    linked = identities.filter(pk=models.OuterRef("identity_id"), user_id=models.OuterRef("user_id"),
                               provider_id=models.OuterRef("provider_id"))
    admission = events.filter(
        action="account_provisioned", outcome="success", user_id=models.OuterRef("user_id"),
        workspace_id=models.OuterRef("workspace_id"), occurred_at__gte=models.OuterRef("created_at"),
    ).filter(models.Exists(linked))
    memberships.filter(models.Exists(admission)).update(
        provisioned_by=models.Subquery(admission.order_by("occurred_at").values("identity_id")[:1]),
    )
    registrations = apps.get_model("app_core", "IdentityProviderRegistration").objects.using(db)
    configs = apps.get_model("app_core", "IdentityProviderConfiguration").objects.using(db)
    for provider_id, revision_id in configs.filter(active=True).values_list("provider_id", "revision_id"):
        registrations.filter(pk=provider_id, owner="database").update(active_revision=revision_id)


def protect_revocations(apps, schema_editor):
    db = schema_editor.connection.alias
    if (apps.get_model("app_core", "IdentitySubjectState").objects.using(db).exists()
            or apps.get_model("app_core", "IdentitySyncReceipt").objects.using(db).exists()
            or apps.get_model("app_core", "WorkspaceMembership").objects.using(db).filter(
                models.Q(suspended_at__isnull=False) | models.Q(revoked_at__isnull=False)).exists()):
        raise RuntimeError("Cannot discard identity revocations or synchronization history.")


class Migration(migrations.Migration):
    dependencies = [
        ("app_core", "0093_chat_source_switch"),
        ("app_core", "0097_federated_sign_in_exchange"),
    ]

    operations = [
        migrations.AddField(
            model_name='identitygroupverification',
            name='revoked_at',
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name='identityproviderregistration',
            name='active_revision',
            field=models.CharField(blank=True, max_length=64),
        ),
        migrations.AddField(
            model_name='workspacemembership',
            name='provisioned_by',
            field=models.CharField(blank=True, max_length=64),
        ),
        migrations.AddField(
            model_name='workspacemembership',
            name='revoked_at',
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name='workspacemembership',
            name='suspended_at',
            field=models.DateTimeField(null=True),
        ),
        migrations.CreateModel(
            name='IdentitySubjectState',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('subject_digest', models.CharField(max_length=64)),
                ('observed_at', models.DateTimeField()),
                ('enabled', models.BooleanField()),
                ('changed_at', models.DateTimeField(null=True)),
                ('provider', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to='app_core.identityproviderregistration')),
            ],
            options={
                'constraints': [models.UniqueConstraint(fields=('provider', 'subject_digest'), name='identity_subject_state_unique')],
            },
        ),
        migrations.CreateModel(
            name='IdentitySyncReceipt',
            fields=[
                ('request_id', models.UUIDField(primary_key=True, serialize=False)),
                ('revision', models.CharField(max_length=64)),
                ('observed_at', models.DateTimeField()),
                ('completed_at', models.DateTimeField(auto_now_add=True)),
                ('kind', models.CharField(max_length=16)),
                ('payload_digest', models.CharField(max_length=64)),
                ('counts', models.JSONField()),
                ('provider', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to='app_core.identityproviderregistration')),
            ],
            options={
                'indexes': [models.Index(fields=['provider', 'kind', 'observed_at'], name='identity_snapshot_time')],
            },
        ),
        migrations.RunPython(recover_admissions, protect_revocations),
    ]
