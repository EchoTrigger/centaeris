import re
import uuid

import django.db.models.deletion
from django.db import migrations, models
from django.utils import timezone


def register_existing_sources(apps, schema_editor):
    alias = schema_editor.connection.alias
    bindings = apps.get_model("app_core", "ExternalIdentity").objects.using(alias)
    attempts = apps.get_model("app_core", "SsoAuthorizationAttempt").objects.using(alias)
    registrations = apps.get_model("app_core", "IdentityProviderRegistration").objects.using(alias)
    events = apps.get_model("app_core", "IdentityAuditEvent").objects.using(alias)
    if bindings.filter(subject__regex=r"^\s*$").exists():
        raise RuntimeError("Invalid external identity subject. Review the deployment's identity records.")

    # An attempt also records a configured namespace, even after the last unlink.
    fields = ("provider_id", "provider_fingerprint")
    pairs = bindings.values_list(*fields).union(attempts.values_list(*fields))
    fingerprints = {}
    for provider_id, fingerprint in pairs:
        if (not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", provider_id)
                or not re.fullmatch(r"[0-9a-f]{64}", fingerprint)
                or fingerprints.setdefault(provider_id, fingerprint) != fingerprint):
            raise RuntimeError("Invalid or conflicting OAuth registrations. Review the deployment's identity records.")

    for provider_id, fingerprint in fingerprints.items():
        registrations.create(provider_id=provider_id, protocol="oauth2", owner="deployment", fingerprint=fingerprint)
        events.create(action="provider_imported", outcome="success", provider_id=provider_id,
                      resource_type="identity_provider", resource_id=provider_id)

    # These attempts predate configuration revisions. Keep existing browser sessions intact.
    attempts.filter(consumed_at__isnull=True).update(consumed_at=timezone.now())


def protect_registrations(apps, schema_editor):
    alias = schema_editor.connection.alias
    for name in ("IdentityProviderRegistration", "IdentityAuditEvent"):
        if apps.get_model("app_core", name).objects.using(alias).exists():
            raise RuntimeError("Cannot discard registered identity providers or audit history.")


class Migration(migrations.Migration):

    dependencies = [
        ('app_core', '0087_remove_installation_token'),
    ]

    operations = [
        migrations.CreateModel(
            name='IdentityProviderRegistration',
            fields=[
                ('provider_id', models.CharField(max_length=64, primary_key=True, serialize=False)),
                ('protocol', models.CharField(max_length=24)),
                ('owner', models.CharField(max_length=24)),
                ('fingerprint', models.CharField(max_length=64)),
                ('registered_at', models.DateTimeField(auto_now_add=True)),
            ],
        ),
        migrations.AddField(
            model_name='ssoauthorizationattempt',
            name='provider_revision',
            field=models.CharField(blank=True, max_length=64),
        ),
        migrations.AddField(
            model_name='ssoauthorizationattempt',
            name='request_id',
            field=models.UUIDField(default=uuid.uuid4),
        ),
        migrations.CreateModel(
            name='IdentityAuditEvent',
            fields=[
                ('event_id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('occurred_at', models.DateTimeField(auto_now_add=True)),
                ('request_id', models.UUIDField(db_index=True, default=uuid.uuid4)),
                ('action', models.CharField(max_length=32)),
                ('outcome', models.CharField(max_length=16)),
                ('reason_code', models.CharField(blank=True, max_length=64)),
                ('actor_id', models.PositiveBigIntegerField(null=True)),
                ('user_id', models.PositiveBigIntegerField(null=True)),
                ('workspace_id', models.CharField(blank=True, max_length=64)),
                ('resource_type', models.CharField(max_length=32)),
                ('resource_id', models.CharField(blank=True, max_length=64)),
                ('provider_id', models.CharField(blank=True, max_length=64)),
                ('identity_id', models.CharField(blank=True, max_length=64)),
                ('revision', models.CharField(blank=True, max_length=64)),
            ],
            options={
                'constraints': [models.CheckConstraint(condition=models.Q(models.Q(('outcome', 'success'), ('reason_code', '')), models.Q(('outcome', 'rejected'), models.Q(('reason_code', ''), _negated=True)), _connector='OR'), name='identity_audit_outcome_reason')],
            },
        ),
        migrations.CreateModel(
            name='IdentityProviderRevision',
            fields=[
                ('revision', models.CharField(max_length=64, primary_key=True, serialize=False)),
                ('observed_at', models.DateTimeField(auto_now_add=True)),
                ('provider', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to='app_core.identityproviderregistration')),
            ],
        ),
        migrations.RunPython(register_existing_sources, protect_registrations),
    ]
