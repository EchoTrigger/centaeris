from datetime import timedelta

from django.db import migrations, models
from django.utils import timezone


def bound_existing_logins(apps, schema_editor):
    logins = apps.get_model("app_core", "BrowserLoginSession").objects.using(schema_editor.connection.alias)
    now = timezone.now()
    unbounded = logins.filter(expire_date__isnull=True)
    unbounded.filter(external_identity_id="", user_id__isnull=False).update(expire_date=now + timedelta(days=30))
    # An incomplete external or unowned record must never acquire login authority.
    unbounded.update(expire_date=now)


class Migration(migrations.Migration):
    dependencies = [("app_core", "0091_federated_sessions")]

    operations = [
        migrations.AddField("browserloginsession", "last_seen_at", models.DateTimeField(null=True)),
        migrations.RunPython(bound_existing_logins, migrations.RunPython.noop),
        migrations.AlterField("browserloginsession", "expire_date", models.DateTimeField("expire date", db_index=True)),
    ]
