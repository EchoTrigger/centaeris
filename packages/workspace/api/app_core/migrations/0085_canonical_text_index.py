"""Backfill verified metadata alongside existing blocks in backfill_material_blocks."""

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("app_core", "0084_canonical_text_blocks"),
    ]

    operations = [
        migrations.CreateModel(
            name="CanonicalTextIndex",
            fields=[
                ("representation", models.OneToOneField(
                    on_delete=django.db.models.deletion.CASCADE, primary_key=True,
                    related_name="canonicalIndex", serialize=False, to="app_core.derivedrepresentation",
                )),
                ("canonicalSha256", models.CharField(max_length=71)),
                ("canonicalSizeBytes", models.PositiveBigIntegerField()),
                ("lineCount", models.PositiveBigIntegerField()),
                ("blockFirstLines", models.JSONField()),
                ("pages", models.JSONField()),
            ],
        ),
    ]
