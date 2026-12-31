from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("app_core", "0115_chat_child")]

    operations = [
        migrations.AddField(
            model_name="chatchild",
            name="rejected_attempt_id",
            field=models.CharField(max_length=64, null=True, unique=True),
        ),
    ]
