"""Create the same initial publication as a migrated single-target rule in tests."""
from .models import IdentityGroupRule, IdentityGroupRuleDefinition


def published_rule(**kwargs):
    rule = IdentityGroupRule(version=1, **kwargs)
    rule.mode = "directory" if rule.directory_group_id else "basic"
    rule.definition = IdentityGroupRuleDefinition.objects.create(
        id=rule.id, workspace_id=rule.target.group.workspace_id, provider_id=rule.provider_id,
        state="active", version=1, name=str(rule.id), published_name=str(rule.id),
        draft={
            "mode": rule.mode, "conditions": rule.conditions, "groupIds": [rule.target_id],
            "directoryGroupId": str(rule.directory_group_id) if rule.directory_group_id else None,
            "excludedUserIds": [],
        },
    )
    rule.save()
    return rule
