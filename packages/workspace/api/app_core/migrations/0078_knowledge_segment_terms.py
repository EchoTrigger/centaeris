import django.contrib.postgres.indexes
import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("app_core", "0077_workspace_directory_encoding")]

    operations = [
        migrations.CreateModel(
            name="KnowledgeSegmentTerms",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("version", models.CharField(max_length=71)),
                ("textSha256", models.CharField(max_length=71)),
                ("length", models.PositiveIntegerField()),
                ("frequencies", models.JSONField()),
                ("segment", models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE,
                    related_name="termIndexes", to="app_core.knowledgesegment",
                )),
            ],
            options={
                "indexes": [django.contrib.postgres.indexes.GinIndex(
                    fields=["frequencies"], name="segment_term_frequencies_gin",
                )],
                "constraints": [models.UniqueConstraint(
                    fields=("segment", "version"), name="unique_segment_term_version",
                )],
            },
        ),
    ]
