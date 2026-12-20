from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("app_core", "0080_explicit_answer_citations")]

    operations = [
        # Historical tombstones have no prior status and cannot be restored.
        migrations.AddField(
            model_name="sourceobject",
            name="deletedFromStatus",
            field=models.CharField(max_length=32, blank=True, default=""),
        ),
        migrations.AddField(
            model_name="sourceobject",
            name="purgedAt",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.RemoveConstraint(model_name="sourceobject", name="unique_source_object_path"),
        migrations.AddConstraint(
            model_name="sourceobject",
            constraint=models.UniqueConstraint(
                fields=["source", "displayPath"],
                condition=~models.Q(status="deleted"),
                name="unique_source_object_path",
            ),
        ),
    ]
