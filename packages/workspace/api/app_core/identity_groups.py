"""Reconcile sign-in and directory evidence and recheck group membership at the point of use."""
from uuid import uuid4

from django.db.models import Exists, F, OuterRef, Q, Subquery
from django.db.models.functions import Now
from django.utils import timezone

from .identity_group_plan import published_rules
from .identity_provisioning import application_key
from .login_sessions import absolute_deadline
from .models import (
    DirectoryGroup, IdentityAuditEvent, IdentityGroup, IdentityGroupMatch, IdentityGroupPause,
    IdentityGroupRevocation, IdentityGroupRule, IdentityGroupRuleExclusion, IdentityGroupVerification,
    IdentitySubjectState, WorkspaceMembership,
)
from .sso_config import providers


def retained_only_groups(workspace_id):
    """Reject new bindings to managed groups without a remaining non-deleted rule."""
    live = IdentityGroupRule.objects.filter(
        definition__workspace_id=workspace_id, definition__deleted_at=None,
    ).values("target_id")
    return IdentityGroup.objects.filter(group__workspace_id=workspace_id).exclude(pk__in=live)


def directory_members():
    return DirectoryGroup.members.through.objects.filter(
        directorygroup__deleted_at__isnull=True,
        directorygroup__connection__managed=True,
        directoryuser__connection_id=F("directorygroup__connection_id"),
        directoryuser__identity__provider_id=F("directorygroup__connection_id"),
        directoryuser__linked_user_id=F("directoryuser__identity__user_id"),
        directoryuser__deleted_at__isnull=True,
        directoryuser__active=True,
    )


def eligible_group_matches(workspace_id, *, at=None):
    """Verified contributions before resolving conflicting targets."""
    at = Now() if at is None else at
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
    directory = directory_members().filter(
        directorygroup_id=OuterRef("rule__directory_group_id"),
        directorygroup__connection_id=OuterRef("rule__provider_id"),
        directoryuser__identity_id=OuterRef("verification__identity_id"),
    )
    excluded = IdentityGroupRuleExclusion.objects.filter(
        definition_id=OuterRef("rule__definition_id"), user_id=OuterRef("verification__membership__user_id"),
    )
    # Check ownership and the live provider generation once per execution. Keeping
    # this a scalar lookup bounds the join search in both arms of the conflict check.
    # Correlate both workspace joins by their keys. A planner that estimates a
    # new workspace at one row otherwise scans its groups × definitions per match.
    owner = IdentityGroupRule.objects.filter(
        pk=OuterRef("rule_id"), target_id=OuterRef("rule__target_id"),
        definition_id=OuterRef("rule__definition_id"),
        target__group__workspace_id=workspace_id, target__group__kind="custom",
        definition__workspace_id=workspace_id, definition__provider_id=F("provider_id"),
        definition__version__gte=F("version"), provider__enabled=True,
        provider__active_revision=OuterRef("source_revision"), provider__access_revision=OuterRef("access_revision"),
        provider__fingerprint=OuterRef("verification__identity__provider_fingerprint"),
        provider__identityproviderrevision__pk=OuterRef("source_revision"),
    )
    return IdentityGroupMatch.objects.filter(
        valid_until__gt=at, source_revision=F("verification__revision_id"),
        access_revision=F("verification__access_revision"),
        verification__membership__workspace_id=workspace_id,
        verification__membership__suspended_at__isnull=True,
        verification__membership__user_id=F("verification__identity__user_id"),
        verification__identity__provider_id=Subquery(owner.values("provider_id")),
        verification__revision_id__in=[source.revision for source in sources],
        verification__expires_at__gt=at,
    ).filter(~Exists(paused), ~Exists(excluded)).filter(
        Q(rule__directory_group_id=None, verification__revision_id__in=profiles)
        | (Q(verification__directory_verified=True) & Exists(directory))
    )


def active_group_matches(workspace_id, *, issued_at=None, at=None):
    eligible = eligible_group_matches(workspace_id, at=at)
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


def _record_cutoffs(cutoffs):
    """Provider and membership locks serialize these updates, including SCIM and unlink."""
    if not cutoffs:
        return
    previous = IdentityGroupRevocation.objects.filter(
        membership_id__in={m for m, _, _ in cutoffs}, provider_id__in={p for _, p, _ in cutoffs},
        group_id__in={g for _, _, g in cutoffs},
    ).values_list("membership_id", "provider_id", "group_id", "revoked_at")
    for member, provider, group, when in previous:
        key = (member, provider, group)
        if key in cutoffs and when >= cutoffs[key]:
            del cutoffs[key]
    IdentityGroupRevocation.objects.bulk_create([
        IdentityGroupRevocation(membership_id=m, provider_id=p, group_id=g, revoked_at=at)
        for (m, p, g), at in cutoffs.items()
    ], update_conflicts=True, unique_fields=["membership", "provider", "group"], update_fields=["revoked_at"])


def _evidence(verification):
    return {
        "evidence_started_at": verification.started_at, "source_revision": verification.revision_id,
        "access_revision": verification.access_revision, "valid_until": verification.expires_at,
    }


def _replace_matches(matches, wanted, *, request_id, actor_id, expired=False, renewal=None, mutable=None):
    """Only a fresh observation may renew its surviving pairs. Directory changes never do."""
    existing = {(vid, rid): (pk, group, until) for vid, rid, pk, group, until in matches.values_list(
        "verification_id", "rule_id", "pk", "rule__target_id", "valid_until",
    )}
    if renewal:
        existing = {pair: row for pair, row in existing.items() if pair[1] in mutable}
        retained = existing.keys() & wanted
        if retained:
            IdentityGroupMatch.objects.filter(pk__in=[existing[pair][0] for pair in retained]).update(
                **_evidence(renewal),
            )
    removed, added = existing.keys() - wanted, wanted - existing.keys()
    if not removed and not added:
        return
    # A workspace removal can cascade through the verification while we wait.
    # Recheck the affected members under lock before writing cutoffs or grants.
    verifications = (
        IdentityGroupVerification.objects.select_related("identity", "membership")
        .select_for_update(of=("membership",)).order_by("membership__workspace_id", "membership_id")
        .in_bulk({vid for vid, _ in removed | added})
    )
    removed = {pair for pair in removed if pair[0] in verifications}
    added = {pair for pair in added if pair[0] in verifications}
    now = timezone.now()
    cutoffs, events = {}, []
    for vid, rid in removed | added:
        verification = verifications[vid]
        if (vid, rid) in removed:
            _, group, until = existing[vid, rid]
            key = verification.membership_id, verification.identity.provider_id, group
            when = min(until, verification.expires_at) if expired else now
            cutoffs[key] = max(cutoffs.get(key, when), when)
        events.append(IdentityAuditEvent(
            action="identity_group_unmatched" if (vid, rid) in removed else "identity_group_matched",
            outcome="success", actor_id=actor_id, request_id=request_id,
            provider_id=verification.identity.provider_id, user_id=verification.membership.user_id,
            workspace_id=verification.membership.workspace_id, identity_id=verification.identity_id,
            revision=verification.revision_id, resource_type="identity_group_rule", resource_id=str(rid),
        ))
    if removed:
        _record_cutoffs(cutoffs)
        IdentityGroupMatch.objects.filter(pk__in=[existing[key][0] for key in removed]).delete()
    IdentityGroupMatch.objects.bulk_create([
        IdentityGroupMatch(verification_id=vid, rule_id=rid, **_evidence(verifications[vid])) for vid, rid in added
    ])
    IdentityAuditEvent.objects.bulk_create(events)


def revoke_matches(matches, actor_id, *, request_id=None):
    _replace_matches(matches, set(), request_id=request_id or uuid4(), actor_id=actor_id)


def expire_matches(matches, actor_id, *, request_id=None):
    due = matches.filter(Q(valid_until__lte=Now()) | Q(verification__expires_at__lte=Now()))
    _replace_matches(due, set(), request_id=request_id or uuid4(), actor_id=actor_id, expired=True)


def revoke_identity_matches(identity, actor_id):
    """Retain per-group cutoffs before unlinking cascades through the sign-in evidence."""
    revoke_matches(IdentityGroupMatch.objects.filter(verification__identity=identity), actor_id)


def revoke_rule_matches(rule_ids, actor_id, *, request_id=None):
    """Keep the cutoff even when an edit replaces a rule with a new identifier."""
    revoke_matches(IdentityGroupMatch.objects.filter(rule_id__in=rule_ids), actor_id, request_id=request_id)


def verified_directory_edges(provider_id, user_ids=None, *, at=None):
    members = directory_members().filter(directorygroup__connection_id=provider_id)
    if user_ids is not None:
        members = members.filter(directoryuser_id__in=user_ids)
    proof = "directoryuser__identity__identitygroupverification__"
    return members.annotate(
        verification=F(proof + "pk"), verified=F(proof + "directory_verified"), expiry=F(proof + "expires_at"),
        member=F(proof + "membership__user_id"), origin=F(proof + "membership__workspace_id"),
        revision=F(proof + "revision_id"), access=F(proof + "access_revision"),
    ).filter(
        verified=True, expiry__gt=Now() if at is None else at, member=F("directoryuser__linked_user_id"),
        directorygroup__connection__provider__enabled=True,
        directorygroup__connection__provider__active_revision=F("revision"),
        directorygroup__connection__provider__access_revision=F("access"),
        directoryuser__identity__provider_fingerprint=F("directorygroup__connection__provider__fingerprint"),
    )


def _directory_pairs(provider_id, *, user_ids=None, verification_id=None, rule_ids=None, target_ids=None):
    rule = "directorygroup__identitygrouprule__"
    pairs = verified_directory_edges(provider_id, user_ids).annotate(
        grant=F(rule + "pk"), source=F(rule + "provider_id"), scope=F(rule + "target__group__workspace_id"),
        definition=F(rule + "definition_id"), state=F(rule + "definition__state"),
        owner=F(rule + "definition__provider_id"), workspace=F(rule + "definition__workspace_id"),
        version=F(rule + "version"), published=F(rule + "definition__version"),
    ).filter(
        source=provider_id, owner=provider_id, workspace=F("scope"), origin=F("scope"), published__gte=F("version"),
    )
    if verification_id is not None:
        pairs = pairs.filter(verification=verification_id)
    if rule_ids is not None:
        pairs = pairs.filter(grant__in=rule_ids)
    if target_ids is not None:
        # Bound the group side of the join during publication as well as the
        # execution side. A large workspace may have hundreds of other groups.
        pairs = pairs.annotate(target=F(rule + "target_id")).filter(target__in=target_ids)
    excluded = IdentityGroupRuleExclusion.objects.filter(
        definition_id=OuterRef("definition"), user_id=OuterRef("member"),
    )
    # A removal also ends frozen evidence. Re-adding the edge cannot create it again.
    retained = IdentityGroupMatch.objects.filter(
        verification_id=OuterRef("verification"), rule_id=OuterRef("grant"),
        source_revision=OuterRef("revision"), access_revision=OuterRef("access"), valid_until__gt=Now(),
    )
    return set(pairs.filter(~Exists(excluded)).filter(
        Q(state="active") | Exists(retained),
    ).values_list("verification", "grant"))


def refresh_directory_groups(connection, user_ids=None, *, rule_ids=None, actor_id=None, request_id=None,
                             target_ids=None):
    """Reconcile only directory rules inside the caller's provider transaction. Never extend a sign-in."""
    matches = IdentityGroupMatch.objects.filter(rule__provider_id=connection.pk, rule__directory_group__isnull=False)
    if user_ids is not None:
        matches = matches.filter(verification__identity__directory_user__pk__in=user_ids)
    if rule_ids is not None:
        matches = matches.filter(rule_id__in=rule_ids)
    expire_matches(matches, actor_id, request_id=request_id)
    wanted = _directory_pairs(connection.pk, user_ids=user_ids, rule_ids=rule_ids, target_ids=target_ids)
    _replace_matches(matches, wanted, request_id=request_id or uuid4(), actor_id=actor_id)


def locked_memberships(user_id, provider):
    memberships = WorkspaceMembership.objects.select_for_update().filter(
        user_id=user_id, workspace__status="active",
    )
    if provider.workspace_ids is not None:
        memberships = memberships.filter(workspace_id__in=provider.workspace_ids)
    return memberships.order_by("workspace_id")


def reconcile_identity_groups(identity, provider, registration, principal, attempt, *, plan, directory_user=None,
                              memberships=None):
    """Consume only a plan rechecked under the provider lock. Never run CEL in this transaction."""
    directory_verified = (
        directory_user is not None and "login" in principal.capabilities
        and directory_user.connection_id == registration.pk and directory_user.identity_id == identity.pk
        and directory_user.linked_user_id == identity.user_id
    )
    if not provider.allowed_attributes and not directory_verified:
        return
    if memberships is None:
        memberships = locked_memberships(identity.user_id, provider)
        if not directory_verified:
            profiles = IdentityGroupRule.objects.filter(provider=registration, directory_group__isnull=True)
            memberships = memberships.filter(workspace_id__in=profiles.values("definition__workspace_id"))
    workspaces = plan.check_current(provider, [membership.workspace_id for membership in memberships])
    directory = ()
    if directory_verified:
        directory = published_rules(IdentityGroupRule.objects.filter(
            provider=registration, directory_group__isnull=False,
        ))
    for membership in memberships:
        if not directory_verified and membership.workspace_id not in workspaces:
            continue
        _verify_membership(membership, identity, provider, registration, principal, attempt,
                           plan, directory, directory_verified)


def _eligible_rules(plan, directory, membership, provider_id, started_at):
    """Allow an old miss to withdraw an unchanged execution, never a new assignment."""
    candidates = [
        rule for rule in (*plan.rules, *directory)
        if rule.workspace_id == membership.workspace_id
        and (rule.published_at is None or rule.published_at < started_at)
        and (rule.activated_at is None or rule.activated_at < started_at
             or (rule.mode != "directory" and rule.pk not in plan.matched_ids))
    ]
    if not candidates:
        return set()
    blocked = IdentityGroupRevocation.objects.filter(
        membership=membership, provider_id=provider_id, revoked_at__gte=started_at,
    ).values_list("group_id", flat=True).union(
        IdentityGroupRule.objects.filter(
            provider_id=provider_id, definition__exclusions__user_id=membership.user_id,
            definition__workspace_id=membership.workspace_id,
        ).values_list("target_id", flat=True),
        all=True,
    )
    denied = set(blocked)
    return {rule.pk for rule in candidates if rule.target_id not in denied}


def _verify_membership(membership, identity, provider, registration, principal, attempt, plan, directory, directory_verified):
    prior = IdentityGroupMatch.objects.filter(verification_id=OuterRef("pk"))
    verification = IdentityGroupVerification.objects.filter(
        membership=membership, identity=identity,
    ).annotate(
        expired=Exists(prior.filter(valid_until__lte=Now())),
        clamp=Exists(prior.filter(valid_until__gt=OuterRef("expires_at"))),
    ).first()
    if verification and attempt.started_at <= verification.started_at:
        return
    # Only pre-existing barriers can make this observation stale. A cutoff
    # recorded below protects earlier jobs while permitting this new login.
    mutable = _eligible_rules(plan, directory, membership, provider.provider_id, attempt.started_at)
    if not verification:
        cutoff = IdentitySubjectState.objects.filter(**application_key(principal)).values_list(
            "changed_at", flat=True,
        ).first()
        verification = IdentityGroupVerification(membership=membership, identity=identity, revoked_at=cutoff)
    else:
        # Never let a later, longer shared verification revive a grant across
        # an expiry or a provider generation change.
        if verification.expired or verification.expires_at <= timezone.now():
            expire_matches(verification.matches.all(), attempt.actor_id)
        if (verification.revision_id != provider.revision
                or verification.access_revision != registration.access_revision):
            revoke_matches(verification.matches.all(), attempt.actor_id)
        elif verification.clamp:
            verification.matches.filter(valid_until__gt=verification.expires_at).update(
                valid_until=verification.expires_at,
            )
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
    wanted = {(verification.pk, rid) for rid in plan.matched_ids & mutable}
    if directory:
        wanted.update(_directory_pairs(registration.pk, verification_id=verification.pk, rule_ids=mutable))
    _replace_matches(verification.matches.all(), wanted, renewal=verification, mutable=mutable,
                     request_id=attempt.request_id, actor_id=attempt.actor_id)
