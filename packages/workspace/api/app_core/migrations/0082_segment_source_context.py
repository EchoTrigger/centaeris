from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("app_core", "0081_source_file_trash")]

    operations = [
        migrations.AddField(
            model_name="knowledgesegment",
            name="contextSpans",
            field=models.JSONField(default=list, blank=True),
        ),
    ]
