"""Single-target active rule fixtures shared by sign-in and access tests."""
from .models import IdentityGroupPolicy, IdentityGroupRule


def create_group_rule(*, target, conditions, **source):
    policy = IdentityGroupPolicy.objects.create(
        workspace_id=target.group.workspace_id, name=target.group.name, enabled=True, conditions=conditions,
    )
    return IdentityGroupRule.objects.create(policy=policy, target=target, **source)
