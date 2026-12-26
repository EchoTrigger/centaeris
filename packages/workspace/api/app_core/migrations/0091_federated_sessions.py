"""Index existing signed logins and retire external credentials with no time bounds."""
import uuid

from django.core import signing
from django.db import migrations, models
from django.utils import timezone


def index_browser_logins(apps, schema_editor):
    alias = schema_editor.connection.alias
    logins = apps.get_model("app_core", "BrowserLoginSession").objects.using(alias)
    now = timezone.now()
    batch = []
    for row in logins.iterator(chunk_size=500):
        row.login_id = uuid.uuid4()
        try:
            data = signing.loads(row.session_data, salt="django.contrib.sessions.SessionStore")
        except (signing.BadSignature, ValueError, TypeError):
            # Django cannot authenticate these records. Never infer an owner.
            data = {}
        if isinstance(data, dict):
            owner = data.get("_auth_user_id")
            if isinstance(owner, str) and owner.isascii() and owner.isdigit() and len(owner) <= 19:
                if 0 < int(owner) < 2**63:
                    row.user_id = int(owner)
            if "externalIdentityId" in data and (row.expire_date is None or row.expire_date > now):
                row.expire_date = now
        batch.append(row)
        if len(batch) == 500:
            logins.bulk_update(batch, ["login_id", "user_id", "expire_date"])
            batch.clear()
    if batch:
        logins.bulk_update(batch, ["login_id", "user_id", "expire_date"])
    attempts = apps.get_model("app_core", "SsoAuthorizationAttempt").objects.using(alias)
    attempts.filter(consumed_at__isnull=True).update(consumed_at=now)


def protect_federated_logins(apps, schema_editor):
    logins = apps.get_model("app_core", "BrowserLoginSession").objects.using(schema_editor.connection.alias)
    if logins.exclude(external_identity_id="").exists():
        raise RuntimeError("Cannot discard external login deadlines or revocation state.")


class Migration(migrations.Migration):
    dependencies = [("app_core", "0088_identity_provider_registration")]

    operations = [
        migrations.AddField("browserloginsession", "login_id", models.UUIDField(null=True, editable=False)),
        migrations.AddField("browserloginsession", "user_id", models.PositiveBigIntegerField(null=True, db_index=True)),
        migrations.AddField("browserloginsession", "device_name", models.CharField(blank=True, max_length=64)),
        migrations.AddField("browserloginsession", "authenticated_at", models.DateTimeField(null=True)),
        migrations.AddField("browserloginsession", "external_identity_id",
                            models.CharField(blank=True, db_index=True, max_length=64)),
        migrations.AddField("browserloginsession", "absolute_expires_at", models.DateTimeField(null=True)),
        migrations.AddField("browserloginsession", "upstream_session_digest",
                            models.CharField(blank=True, db_index=True, max_length=64)),
        migrations.AddField("browserloginsession", "reauthenticated_at", models.DateTimeField(null=True)),
        migrations.AddField("browserloginsession", "proof_digest", models.CharField(blank=True, max_length=64)),
        migrations.AddField("browserloginsession", "proof_expires_at", models.DateTimeField(null=True)),
        migrations.AddField("ssoauthorizationattempt", "resume_upstream_digest",
                            models.CharField(blank=True, max_length=64)),
        migrations.RunPython(index_browser_logins, protect_federated_logins),
        migrations.AlterField("browserloginsession", "login_id",
                              models.UUIDField(default=uuid.uuid4, editable=False, unique=True)),
    ]
