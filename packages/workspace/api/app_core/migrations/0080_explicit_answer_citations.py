from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("app_core", "0079_workspace_material_ranking")]

    operations = [
        # Existing runs used every tool source. Only newly admitted runs opt in.
        migrations.AddField(
            model_name="agentrun", name="explicit_answer_citations",
            field=models.BooleanField(default=False, editable=False),
        ),
        migrations.AlterField(
            model_name="agentrun", name="explicit_answer_citations",
            field=models.BooleanField(default=True, editable=False),
        ),
        migrations.AddField(
            model_name="sessioncitationprojection", name="citationRef",
            field=models.CharField(max_length=24, blank=True, default=""),
        ),
    ]
