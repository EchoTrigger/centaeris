"""Reconcile one verified sign-in and resolve group membership at the point of use."""
from django.db.models import Exists, F, OuterRef, Q
from django.db.models.functions import Now
from django.utils import timezone

from .identity_mapping import GroupConditions
from .identity_provisioning import application_key
from .login_sessions import absolute_deadline
from .models import (
    IdentityAuditEvent, IdentityGroupMatch, IdentityGroupPause, IdentityGroupRule,
    IdentityGroupVerification, IdentitySubjectState, WorkspaceMembership,
)
from .sso_config import providers


def active_group_matches(workspace_id, *, issued_at=None):
    # Deployment providers can disappear without a database write. Database changes
    # additionally invalidate the generation in the same query that grants access.
    revisions = [
        source.revision for source in (item.source for item in providers())
        if source.allowed_attributes and (source.workspace_ids is None or workspace_id in source.workspace_ids)
    ]
    paused = IdentityGroupPause.objects.filter(
        workspace_id=workspace_id, user_id=OuterRef("verification__membership__user_id"),
    )
    eligible = IdentityGroupMatch.objects.filter(
        rule__target__group__workspace_id=workspace_id,
        rule__target__group__kind="custom",
        verification__membership__workspace_id=workspace_id,
        verification__membership__suspended_at__isnull=True,
        verification__membership__user_id=F("verification__identity__user_id"),
        verification__identity__provider_id=F("rule__provider_id"),
        verification__identity__provider_fingerprint=F("rule__provider__fingerprint"),
        verification__revision__provider_id=F("rule__provider_id"),
        verification__revision_id__in=revisions,
        verification__revision_id=F("rule__provider__active_revision"),
        verification__access_revision=F("rule__provider__access_revision"),
        rule__provider__enabled=True,
        verification__expires_at__gt=Now(),
    ).filter(~Exists(paused))
    other = eligible.filter(
        verification__membership_id=OuterRef("verification__membership_id"),
        rule__target__exclusive_set=OuterRef("rule__target__exclusive_set"),
    ).exclude(rule__target_id=OuterRef("rule__target_id"))
    current = eligible.filter(Q(rule__target__exclusive_set="") | ~Exists(other))
    if issued_at is not None:
        current = current.filter(
            Q(verification__revoked_at__isnull=True) | Q(verification__revoked_at__lt=issued_at)
        )
    return current


def _record_change(verification, rule_id, attempt, action):
    IdentityAuditEvent.objects.create(
        action=action, outcome="success", actor_id=attempt.actor_id, request_id=attempt.request_id,
        provider_id=verification.identity.provider_id, user_id=verification.membership.user_id,
        workspace_id=verification.membership.workspace_id, identity_id=verification.identity_id,
        revision=verification.revision_id, resource_type="identity_group_rule", resource_id=str(rule_id),
    )


def reconcile_identity_groups(identity, provider, registration, principal, attempt):
    """Run inside associate_identity, after locking the registration and the account."""
    if not provider.allowed_attributes:
        return
    rules = IdentityGroupRule.objects.filter(
        provider=registration, target__group__kind="custom",
    ).select_related("target__group")
    if provider.workspace_ids is not None:
        rules = rules.filter(target__group__workspace_id__in=provider.workspace_ids)
    memberships = WorkspaceMembership.objects.select_for_update().filter(
        user_id=identity.user_id, workspace__status="active",
        workspace_id__in=rules.values("target__group__workspace_id"),
    ).order_by("workspace_id")
    for membership in memberships:
        _verify_membership(membership, identity, provider, registration, principal, attempt, rules)


def _verify_membership(membership, identity, provider, registration, principal, attempt, rules):
    verification = IdentityGroupVerification.objects.filter(membership=membership, identity=identity).first()
    if verification and attempt.started_at <= verification.started_at:
        return
    if not verification:
        # Unlinking removes the verification. The subject's last status change
        # survives relinking, so an earlier job cannot inherit the new grant.
        cutoff = IdentitySubjectState.objects.filter(**application_key(principal)).values_list(
            "changed_at", flat=True,
        ).first()
        verification = IdentityGroupVerification(membership=membership, identity=identity, revoked_at=cutoff)
    now = timezone.now()
    verification.revision_id = provider.revision
    verification.access_revision = registration.access_revision
    verification.started_at = attempt.started_at
    verification.verified_at = now
    verification.expires_at = absolute_deadline(
        provider, principal.authenticated_at or now, principal.expires_at, principal.eligible_until,
    )
    verification.save()
    wanted = {
        rule.pk for rule in rules.filter(target__group__workspace_id=membership.workspace_id)
        if GroupConditions.model_validate(rule.conditions).matches(principal, provider.allowed_attributes)
    }
    existing = set(verification.matches.values_list("rule_id", flat=True))
    removed, added = existing - wanted, wanted - existing
    if removed:
        verification.matches.filter(rule_id__in=removed).delete()
        for rule_id in removed:
            _record_change(verification, rule_id, attempt, "identity_group_revoked")
    if added:
        IdentityGroupMatch.objects.bulk_create(
            [IdentityGroupMatch(verification=verification, rule_id=rule_id) for rule_id in added]
        )
        for rule_id in added:
            _record_change(verification, rule_id, attempt, "identity_group_granted")
