"""Finish the backfill after PostgreSQL has checked the new references."""
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("app_core", "0117_identity_group_policy")]

    operations = [
        migrations.AlterField(
            model_name="identitygrouprule", name="policy",
            field=models.ForeignKey(on_delete=models.CASCADE, related_name="rules",
                                    to="app_core.identitygrouppolicy"),
        ),
        migrations.RemoveConstraint(model_name="identitygrouprule", name="identity_rule_single_source"),
        migrations.RemoveField(model_name="identitygrouprule", name="conditions"),
    ]
