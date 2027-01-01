"""Read-only rule tests. A past login result is not a reusable attribute profile."""
from time import monotonic

from django.db.models import F

from app_core.effective_groups import active_members, effective_group_ids
from app_core.identity_cel_contract import CelBatch, CelInvalid, CelUnavailable
from app_core.identity_contract import SsoRejected, attribute_value
from app_core.identity_group_impact import directory_verifications
from app_core.identity_group_plan import evaluate_batch
from app_core.identity_groups import eligible_group_matches
from app_core.models import IdentityGroupPause, IdentityGroupVerification


def _sample(change, sample):
    source, data = change.source, change.data
    if data.mode == "directory" or not sample.keys() <= source.allowed_attributes:
        raise SsoRejected("identity_groups_invalid", 400)
    deadline = monotonic() + 3
    try:
        if data.mode == "advanced":
            predicate = data.conditions.expression
            fields = set(data.referenced_attributes)
            text_only = fields
        else:
            predicate = data.conditions.model_dump_json().encode()
            fields = data.conditions.attributes
            text_only = {item.attribute for item in data.conditions.conditions if item.operator == "lengthAtMost"}
        values = {key: attribute_value(sample[key]) for key in fields & sample.keys()}
        invalid = frozenset(key for key, value in values.items() if value is None)
        batch = CelBatch(
            (predicate,), tuple((key, value) for key, value in values.items() if key not in invalid),
            source.allowed_attributes, source.revision, invalid,
        )
        matched, = evaluate_batch(batch, deadline=deadline)
    except CelInvalid:
        raise SsoRejected("identity_groups_invalid", 400) from None
    except CelUnavailable:
        raise SsoRejected("identity_group_evaluator_unavailable", 503) from None
    if matched:
        return True, "matched"
    if invalid or any(not isinstance(values[key], str) for key in text_only & values.keys()):
        return False, "invalid_type"
    return False, "missing" if fields - sample.keys() else "not_matched"


def _directory(change, proofs, at):
    current = proofs.filter(
        directory_verified=True, expires_at__gt=at, revision_id=change.source.revision,
        access_revision=change.access_revision, identity__provider_fingerprint=change.source.fingerprint,
        identity__directory_user__connection_id=change.provider_id, identity__directory_user__active=True,
        identity__directory_user__deleted_at=None, identity__directory_user__linked_user_id=F("identity__user_id"),
    )
    if not current.exists():
        return None, "directory_unavailable"
    matched = directory_verifications(
        change.workspace_id, change.provider_id, change.data.directory_group_id, at=at,
    ).filter(pk__in=current).exists()
    return matched, "matched" if matched else "not_matched"


def observe(change, observation, at):
    if observation.kind == "sample":
        matched, reason = _sample(change, observation.sample_attributes)
        return {"kind": "sample", "matched": matched, "reason": reason}

    workspace = change.workspace_id
    members = active_members(workspace).filter(pk=observation.membership_id)
    member = members.first()
    if not member:
        raise SsoRejected("identity_groups_invalid", 400)
    proofs = IdentityGroupVerification.objects.filter(
        membership=member, identity__user_id=member.user_id, identity__provider_id=change.provider_id,
    )
    verified = proofs.order_by("-verified_at").values_list("verified_at", flat=True).first()
    effective = set(effective_group_ids(workspace, members, at=at))
    eligible = eligible_group_matches(workspace, at=at).filter(verification__membership=member)
    blocked = set(eligible.values_list("rule__target_id", flat=True)) - effective
    if change.data.mode == "directory":
        matched, reason = _directory(change, proofs, at)
    else:
        matched, reason = None, "needs_verification"
    return {
        "kind": "member", "matched": matched, "reason": reason,
        "observedAt": at.isoformat(), "verifiedAt": verified.isoformat() if verified else None,
        "paused": IdentityGroupPause.objects.filter(workspace_id=workspace, user_id=member.user_id).exists(),
        "excluded": member.user_id in change.data.excluded_user_ids,
        "currentEffectiveGroupIds": sorted(effective), "currentConflictingGroupIds": sorted(blocked),
    }
