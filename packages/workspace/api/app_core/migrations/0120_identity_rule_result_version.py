"""Keep the original aggregate receipts distinct from per-group effective changes."""
from django.db import migrations, models
from django.db.migrations.exceptions import IrreversibleError


def guard_effective_results(apps, schema_editor):
    receipts = apps.get_model("app_core", "IdentityGroupRuleReceipt").objects.using(schema_editor.connection.alias)
    if receipts.exclude(result_version=1).exists():
        raise IrreversibleError("Cannot replay effective membership receipts under the old contract.")


class Migration(migrations.Migration):
    dependencies = [("app_core", "0119_merge_identity_rule_receipts")]

    operations = [
        migrations.AddField(
            model_name="identitygrouprulereceipt",
            name="result_version",
            field=models.PositiveSmallIntegerField(default=1),
        ),
        migrations.AlterField(
            model_name="identitygrouprulereceipt",
            name="result_version",
            field=models.PositiveSmallIntegerField(default=2),
        ),
        migrations.AddConstraint(
            model_name="identitygrouprulereceipt",
            constraint=models.CheckConstraint(
                condition=models.Q(result_version__in=[1, 2]), name="identity_rule_result_version",
            ),
        ),
        migrations.RunPython(migrations.RunPython.noop, guard_effective_results),
    ]
