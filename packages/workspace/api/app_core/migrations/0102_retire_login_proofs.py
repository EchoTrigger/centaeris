from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ('app_core', '0101_directory_group_access'),
    ]

    operations = [
        migrations.RemoveField(
            model_name='browserloginsession',
            name='proof_digest',
        ),
        migrations.RemoveField(
            model_name='browserloginsession',
            name='proof_expires_at',
        ),
        migrations.RemoveField(
            model_name='browserloginsession',
            name='reauthenticated_at',
        ),
    ]
