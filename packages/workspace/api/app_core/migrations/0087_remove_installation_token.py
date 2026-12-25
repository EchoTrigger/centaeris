from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("app_core", "0086_installation")]

    operations = [
        migrations.RemoveField(model_name="installation", name="token_digest"),
        migrations.RemoveField(model_name="installation", name="expires_at"),
        migrations.RemoveField(model_name="installation", name="generation"),
    ]
