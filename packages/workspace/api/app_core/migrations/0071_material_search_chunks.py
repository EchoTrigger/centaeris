from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("app_core", "0070_source_object_revision"),
    ]

    operations = [
        migrations.AddField(
            model_name="derivedrepresentation",
            name="searchChunkedAt",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="knowledgesegment",
            name="canonicalSpanText",
            field=models.TextField(null=True),
        ),
    ]
