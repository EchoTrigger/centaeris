"""Reconcile sign-in and directory evidence and recheck group membership at the point of use."""
from uuid import uuid4

from django.db.models import Exists, F, OuterRef, Q
from django.db.models.functions import Now
from django.utils import timezone

from .identity_mapping import GroupConditions
from .identity_provisioning import application_key
from .login_sessions import absolute_deadline
from .models import (
    DirectoryGroup, IdentityAuditEvent, IdentityGroupMatch, IdentityGroupPause,
    IdentityGroupRevocation, IdentityGroupRule, IdentityGroupVerification, IdentitySubjectState, WorkspaceMembership,
)
from .sso_config import providers


def _directory_members():
    return DirectoryGroup.members.through.objects.filter(
        directorygroup__deleted_at__isnull=True,
        directorygroup__connection__managed=True,
        directoryuser__connection_id=F("directorygroup__connection_id"),
        directoryuser__identity__provider_id=F("directorygroup__connection_id"),
        directoryuser__linked_user_id=F("directoryuser__identity__user_id"),
        directoryuser__deleted_at__isnull=True,
        directoryuser__active=True,
    )


def active_group_matches(workspace_id, *, issued_at=None):
    # Deployment providers can disappear without a database write. Database changes
    # additionally invalidate the generation in the same query that grants access.
    sources = [
        source for source in (item.source for item in providers())
        if source.workspace_ids is None or workspace_id in source.workspace_ids
    ]
    profiles = [source.revision for source in sources if source.allowed_attributes]
    paused = IdentityGroupPause.objects.filter(
        workspace_id=workspace_id, user_id=OuterRef("verification__membership__user_id"),
    )
    directory = _directory_members().filter(
        directorygroup_id=OuterRef("rule__directory_group_id"),
        directorygroup__connection_id=OuterRef("rule__provider_id"),
        directoryuser__identity_id=OuterRef("verification__identity_id"),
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
        verification__revision_id__in=[source.revision for source in sources],
        verification__revision_id=F("rule__provider__active_revision"),
        verification__access_revision=F("rule__provider__access_revision"),
        rule__provider__enabled=True,
        verification__expires_at__gt=Now(),
    ).filter(~Exists(paused)).filter(
        Q(rule__directory_group_id=None, verification__revision_id__in=profiles)
        | (Q(verification__directory_verified=True) & Exists(directory))
    )
    other = eligible.filter(
        verification__membership_id=OuterRef("verification__membership_id"),
        rule__target__exclusive_set=OuterRef("rule__target__exclusive_set"),
    ).exclude(rule__target_id=OuterRef("rule__target_id"))
    current = eligible.filter(Q(rule__target__exclusive_set="") | ~Exists(other))
    if issued_at is not None:
        revoked = IdentityGroupRevocation.objects.filter(
            membership_id=OuterRef("verification__membership_id"),
            provider_id=OuterRef("rule__provider_id"), group_id=OuterRef("rule__target_id"),
            revoked_at__gte=issued_at,
        )
        current = current.filter(
            Q(verification__revoked_at__isnull=True) | Q(verification__revoked_at__lt=issued_at)
        ).filter(~Exists(revoked))
    return current


def _replace_matches(matches, wanted, *, request_id, actor_id):
    """A pair identifies a verified workspace membership and one rule from that same provider."""
    existing = {(vid, rid): pk for vid, rid, pk in matches.values_list("verification_id", "rule_id", "pk")}
    removed, added = existing.keys() - wanted, wanted - existing.keys()
    if not removed and not added:
        return
    # Provider locks serialize rule edits and sign-ins. Workspace removal instead locks
    # the member before cascading through verifications. Pin only affected members in
    # workspace order and discard pairs whose member was removed while we waited.
    verifications = (
        IdentityGroupVerification.objects.select_related("identity", "membership")
        .select_for_update(of=("membership",))
        .order_by("membership__workspace_id", "membership_id")
        .in_bulk({vid for vid, _ in removed | added})
    )
    removed = {pair for pair in removed if pair[0] in verifications}
    added = {pair for pair in added if pair[0] in verifications}
    targets = dict(IdentityGroupRule.objects.filter(pk__in={rid for _, rid in removed}).values_list("id", "target_id"))
    now = timezone.now()
    revocations, events = [], []
    for vid, rid in removed | added:
        verification = verifications[vid]
        if (vid, rid) in removed:
            revocations.append(IdentityGroupRevocation(
                membership_id=verification.membership_id, provider_id=verification.identity.provider_id,
                group_id=targets[rid], revoked_at=now,
            ))
        events.append(IdentityAuditEvent(
            action="identity_group_unmatched" if (vid, rid) in removed else "identity_group_matched",
            outcome="success", actor_id=actor_id, request_id=request_id,
            provider_id=verification.identity.provider_id, user_id=verification.membership.user_id,
            workspace_id=verification.membership.workspace_id, identity_id=verification.identity_id,
            revision=verification.revision_id, resource_type="identity_group_rule", resource_id=str(rid),
        ))
    if removed:
        IdentityGroupRevocation.objects.bulk_create(
            revocations, update_conflicts=True, unique_fields=["membership", "provider", "group"],
            update_fields=["revoked_at"],
        )
        IdentityGroupMatch.objects.filter(pk__in=[existing[key] for key in removed]).delete()
    IdentityGroupMatch.objects.bulk_create([
        IdentityGroupMatch(verification_id=vid, rule_id=rid) for vid, rid in added
    ])
    IdentityAuditEvent.objects.bulk_create(events)


def revoke_identity_matches(identity, actor_id):
    """Retain per-group cutoffs before unlinking cascades through the sign-in evidence."""
    matches = IdentityGroupMatch.objects.filter(verification__identity=identity)
    _replace_matches(matches, set(), request_id=uuid4(), actor_id=actor_id)


def revoke_rule_matches(rule_ids, actor_id):
    """Keep the cutoff even when an edit replaces a rule with a new identifier."""
    _replace_matches(IdentityGroupMatch.objects.filter(rule_id__in=rule_ids), set(),
                     request_id=uuid4(), actor_id=actor_id)


def _directory_pairs(provider_id, *, user_ids=None, verification_id=None, rule_ids=None):
    members = _directory_members().filter(directorygroup__connection_id=provider_id)
    if user_ids is not None:
        members = members.filter(directoryuser_id__in=user_ids)
    # Each directory edge joins only the rule and verified membership for the same workspace.
    pairs = members.annotate(
        grant=F("directorygroup__identitygrouprule"),
        source=F("directorygroup__identitygrouprule__provider_id"),
        workspace=F("directorygroup__identitygrouprule__target__group__workspace_id"),
        verification=F("directoryuser__identity__identitygroupverification"),
        verified=F("directoryuser__identity__identitygroupverification__directory_verified"),
        expiry=F("directoryuser__identity__identitygroupverification__expires_at"),
        scope=F("directoryuser__identity__identitygroupverification__membership__workspace_id"),
    ).filter(source=provider_id, verified=True, expiry__gt=Now(), workspace=F("scope"))
    if verification_id is not None:
        pairs = pairs.filter(verification=verification_id)
    if rule_ids is not None:
        pairs = pairs.filter(grant__in=rule_ids)
    return set(pairs.values_list("verification", "grant"))


def refresh_directory_groups(connection, user_ids=None, *, rule_ids=None, actor_id=None, request_id=None):
    """Reconcile only directory rules inside the caller's provider transaction. Never extend a sign-in."""
    matches = IdentityGroupMatch.objects.filter(rule__provider_id=connection.pk, rule__directory_group__isnull=False)
    if user_ids is not None:
        matches = matches.filter(verification__identity__directory_user__pk__in=user_ids)
    if rule_ids is not None:
        matches = matches.filter(rule_id__in=rule_ids)
    wanted = _directory_pairs(connection.pk, user_ids=user_ids, rule_ids=rule_ids)
    _replace_matches(matches, wanted, request_id=request_id or uuid4(), actor_id=actor_id)


def reconcile_identity_groups(identity, provider, registration, principal, attempt, *, directory_user=None):
    """Only a sign-in can attest to a directory binding. Profile sync cannot renew it."""
    directory_verified = (
        directory_user is not None and "login" in principal.capabilities
        and directory_user.connection_id == registration.pk and directory_user.identity_id == identity.pk
        and directory_user.linked_user_id == identity.user_id
    )
    if not provider.allowed_attributes and not directory_verified:
        return
    rules = IdentityGroupRule.objects.filter(
        provider=registration, target__group__kind="custom", directory_group__isnull=True,
    )
    memberships = WorkspaceMembership.objects.select_for_update().filter(
        user_id=identity.user_id, workspace__status="active",
    )
    if provider.workspace_ids is not None:
        memberships = memberships.filter(workspace_id__in=provider.workspace_ids)
    if not directory_verified:
        memberships = memberships.filter(workspace_id__in=rules.values("target__group__workspace_id"))
    for membership in memberships.order_by("workspace_id"):
        _verify_membership(membership, identity, provider, registration, principal, attempt, rules, directory_verified)


def _verify_membership(membership, identity, provider, registration, principal, attempt, rules, directory_verified):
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
    verification.directory_verified = directory_verified
    verification.started_at = attempt.started_at
    verification.verified_at = now
    verification.expires_at = absolute_deadline(
        provider, principal.authenticated_at or now, principal.expires_at, principal.eligible_until,
    )
    verification.save()
    wanted = {
        (verification.pk, rule.pk) for rule in rules.filter(target__group__workspace_id=membership.workspace_id)
        if GroupConditions.model_validate(rule.conditions).matches(principal, provider.allowed_attributes)
    }
    if directory_verified:
        wanted.update(_directory_pairs(registration.pk, verification_id=verification.pk))
    _replace_matches(verification.matches, wanted, request_id=attempt.request_id, actor_id=attempt.actor_id)
