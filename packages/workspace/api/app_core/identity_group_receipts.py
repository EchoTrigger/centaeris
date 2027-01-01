"""Replay a completed administrator request only in its original authorization scope."""
from hashlib import sha256
import json

from .identity_contract import SsoRejected
from .models import IdentityGroupRuleReceipt
from .workspace_access import WORKSPACE_ADMIN_ROLES, locked_workspace_membership_for, workspace_membership_for


class RuleRequest:
    def __init__(self, actor, workspace_id, action, resource_id, payload):
        self.actor = actor
        self.workspace_id = workspace_id
        self.request_id = payload["requestId"]
        self.action = action
        resource = str(resource_id) if resource_id is not None else None
        encoded = json.dumps([action, resource, payload], sort_keys=True, separators=(",", ":"))
        self.digest = sha256(encoded.encode()).hexdigest()

    def replay(self, *, locked=False):
        # The workspace row serializes competing requests, including creates with no rule ID yet.
        lookup = locked_workspace_membership_for if locked else workspace_membership_for
        if not lookup(self.actor, self.workspace_id, allowed_roles=WORKSPACE_ADMIN_ROLES):
            raise SsoRejected("workspace_not_found", 404)
        receipt = IdentityGroupRuleReceipt.objects.filter(
            workspace_id=self.workspace_id, actor=self.actor, request_id=self.request_id,
        ).first()
        if receipt is None:
            return None
        if receipt.request_digest != self.digest or receipt.action != self.action:
            raise SsoRejected("identity_groups_conflict", 409)
        subject = {"revision": receipt.revision, "ruleId": str(receipt.rule_id) if receipt.rule_id else None}
        if receipt.result_version == 1:
            return {
                **subject, "kind": "historical", "requestId": str(receipt.request_id),
                "action": receipt.action, "historicalImpact": receipt.impact,
            }
        if receipt.result_version != 2:
            raise SsoRejected("identity_groups_conflict", 409)
        return {**subject, "impact": receipt.impact}

    def record(self, result):
        """Called under the workspace lock, in the same transaction as the mutation."""
        IdentityGroupRuleReceipt.objects.create(
            workspace_id=self.workspace_id, actor=self.actor, request_id=self.request_id,
            action=self.action, request_digest=self.digest, revision=result["revision"],
            rule_id=result["ruleId"], impact=result["impact"],
        )
        return result
