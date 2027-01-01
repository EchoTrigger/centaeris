"""Project assignment and effective membership changes without writing or replaying login attributes."""
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from hashlib import sha256
import json

from django.db import connection
from django.db.models import F, Q

from .identity_contract import SsoRejected
from .identity_group_projection import project_memberships, resolve_memberships
from .identity_groups import active_group_matches, directory_members, eligible_group_matches, verified_directory_edges
from .models import (
    IdentityGroup, IdentityGroupMatch, IdentityGroupPause, IdentityGroupRule, IdentityGroupVerification,
    IdentityGroupRevocation, SourceAudience, WorkspaceGroup, WorkspaceMembership,
)


def _database_time():
    with connection.cursor() as cursor:
        cursor.execute("SELECT statement_timestamp()")
        return cursor.fetchone()[0]


@dataclass(frozen=True)
class ExpectedMemberships:
    """Internal postconditions. Neither the member IDs nor the cutoffs leave the transaction."""
    related: set
    assignments: set
    effective: set
    revoked: set
    expires_at: datetime | None
    verification_expiries: dict

    def verify(self, change, started):
        at = _database_time()
        if self.expires_at is not None and self.expires_at <= at:
            raise SsoRejected("identity_groups_changed", 409)
        # A shared verification can change without altering membership
        # or even the earliest deadline among the affected sources.
        if self.verification_expiries:
            persisted = IdentityGroupVerification.objects.filter(
                pk__in=self.verification_expiries, membership__workspace_id=change.workspace_id,
            ).values_list("pk", "expires_at")
            if dict(persisted) != self.verification_expiries:
                raise SsoRejected("identity_groups_changed", 409)
        if change.rule:
            current = IdentityGroupMatch.objects.filter(
                rule__definition=change.rule, verification__membership__workspace_id=change.workspace_id,
                valid_until__gt=at, verification__expires_at__gt=at,
            ).values_list("verification__membership_id", "rule__target_id")
            if set(current) != self.assignments:
                raise RuntimeError("identity_rule_assignment_mismatch")
        if self.revoked:
            cutoffs = IdentityGroupRevocation.objects.filter(
                membership__workspace_id=change.workspace_id, provider_id=change.rule.provider_id,
                group_id__in=self.related, revoked_at__gte=started,
            ).values_list("membership_id", "group_id")
            if not self.revoked.issubset(cutoffs):
                raise RuntimeError("identity_rule_cutoff_missing")
        effective = active_group_matches(change.workspace_id, at=at).filter(
            rule__target_id__in=self.related,
        ).values_list("verification__membership_id", "rule__target_id")
        if set(effective) != self.effective:
            raise RuntimeError("identity_rule_membership_mismatch")
        if self.expires_at is not None and self.expires_at <= _database_time():
            raise SsoRejected("identity_groups_changed", 409)


@dataclass(frozen=True)
class ChangePreview:
    affected_group_ids: list[str]
    conflicts: list[dict]
    impact: dict | None = None
    fingerprint: str = ""
    retention: dict | None = None
    expected: ExpectedMemberships | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True)
class ImpactScope:
    current: dict[str, str]
    proposed: dict[str, str]
    targets: set[str]
    related: set[str]
    providers: set[str]


def impact_scope(change):
    """Find the providers that can affect this decision, including both exclusive sets."""
    managed = IdentityGroup.objects.filter(group__workspace_id=change.workspace_id, group__kind="custom")
    rows = list(managed.values_list("pk", "exclusive_set", "rules__provider_id", "rules__definition_id"))
    current = {gid: key for gid, key, _, _ in rows}
    proposed = current.copy()
    targets = set()
    providers = {change.provider_id} if change.provider_id else set()
    if change.rule:
        providers.add(change.rule.provider_id)
        targets.update(gid for gid, _, _, rule in rows if rule == change.rule.pk)
    if change.data:
        targets.update(change.data.group_ids)
        proposed.update(change.data.initial_exclusive_sets)
    if change.group_id:
        targets.add(change.group_id)
        proposed[change.group_id] = change.exclusive_set
    pools = {key for gid in targets for key in (current.get(gid), proposed.get(gid)) if key}
    related = targets | {gid for gid, key in current.items() if key in pools}
    if change.intent not in ("save", "test"):
        providers.update(provider for gid, _, provider, _ in rows if provider and gid in related)
    return ImpactScope(current, proposed, targets, related, providers)


def directory_verifications(workspace_id, provider_id, directory_group_id, *, at=None):
    edges = verified_directory_edges(provider_id, at=at).filter(
        directorygroup_id=directory_group_id, origin=workspace_id,
    )
    return IdentityGroupVerification.objects.filter(pk__in=edges.values("verification"))


def stale_evidence(data):
    stale = (Q(verification__membership__user_id__in=data.excluded_user_ids)
             | ~Q(source_revision=F("rule__provider__active_revision"))
             | ~Q(access_revision=F("rule__provider__access_revision")))
    if data.mode != "directory":
        # A later observation of a frozen rule has no raw profile to re-evaluate.
        stale |= Q(verification__started_at__gt=F("evidence_started_at"))
    return stale


def _linked_members(change):
    data = change.data
    members = WorkspaceMembership.all_objects.filter(workspace_id=change.workspace_id)
    if data.mode == "directory":
        edges = directory_members().filter(directorygroup_id=data.directory_group_id)
        return members.filter(user_id__in=edges.values("directoryuser__linked_user_id"))
    return members.filter(
        user__external_identities__provider_id=change.provider_id,
        user__external_identities__provider_fingerprint=change.source.fingerprint,
    )


def _lock_members(change, targets):
    existing = IdentityGroupMatch.objects.filter(rule__target_id__in=targets)
    affected = Q(pk__in=existing.values("verification__membership_id"))
    if change.intent == "activate":
        affected |= Q(pk__in=_linked_members(change).values("pk"))
    members = WorkspaceMembership.all_objects.filter(affected, workspace_id=change.workspace_id)
    list(members.select_for_update().order_by("pk").values_list("pk", flat=True))


def _activation(change, keep, eligible, evidence, at):
    data = change.data
    members = _linked_members(change)
    evidence["linked"] = sorted(members.values_list("pk", "user_id", "suspended_at"))
    excluded = set(data.excluded_user_ids)
    linked = {mid for mid, uid, suspended in evidence["linked"] if not suspended and uid not in excluded}
    if data.mode == "directory":
        verified = directory_verifications(
            change.workspace_id, change.provider_id, data.directory_group_id, at=at,
        ).exclude(membership__user_id__in=data.excluded_user_ids)
        evidence["directory"] = sorted(verified.values_list(
            "membership_id", "pk", "identity_id", "started_at", "expires_at", "access_revision", "revision_id",
        ))
        paused = IdentityGroupPause.objects.filter(workspace_id=change.workspace_id).values("user_id")
        users = {row[0] for row in evidence["directory"]}
        active = set(verified.filter(membership__suspended_at=None).exclude(
            membership__user_id__in=paused,
        ).values_list("membership_id", flat=True))
        pending = dict.fromkeys(data.group_ids, linked - users)
        after = {(mid, gid) for mid in users for gid in data.group_ids}
        return after, {(mid, gid) for mid in active for gid in data.group_ids}, pending

    # Only equivalent, unexpired profile executions can keep their evidence.
    survivors = IdentityGroupMatch.objects.filter(
        rule__definition=change.rule, rule__target_id__in=keep,
        valid_until__gt=at, verification__expires_at__gt=at,
    ).exclude(stale_evidence(data))
    after = set(survivors.values_list("verification__membership_id", "rule__target_id"))
    retained = defaultdict(set)
    for mid, gid in after:
        retained[gid].add(mid)
    pending = dict.fromkeys(data.group_ids, linked if evidence["linked"] else None)
    for gid, members in retained.items():
        pending[gid] = linked - members
    return after, eligible & after, pending


def project_impact(change, scope, keep, own, *, lock=False):
    """Compare rule contributions separately from access after pause and mutual exclusion."""
    targets = scope.targets
    if lock:
        _lock_members(change, scope.related)

    at = _database_time()
    # A confirmation binds identities, execution rows, proof and deadlines even
    # when the aggregate counts have not changed. Only the digest leaves here.
    # Resolve the bounded workspace execution set once. Joining the definitions
    # against every member can multiply the scan by the number of unrelated rules.
    executions = sorted(IdentityGroupRule.objects.filter(
        target_id__in=scope.related, definition__workspace_id=change.workspace_id,
    ).values_list("pk", "provider_id", "target_id", "version", "definition_id"))
    execution_ids = [row[0] for row in executions]
    matches = IdentityGroupMatch.objects.filter(
        rule_id__in=execution_ids,
        verification__membership__workspace_id=change.workspace_id,
        valid_until__gt=at, verification__expires_at__gt=at,
    )
    evidence = {"matches": sorted(matches.values_list(
        "pk", "rule_id", "verification_id", "verification__membership_id", "rule__target_id",
        "evidence_started_at", "valid_until", "verification__started_at", "verification__expires_at",
        "source_revision", "access_revision", "verification__identity_id",
        "verification__membership__user_id", "verification__membership__suspended_at", named=True,
    ))}
    eligible_ids = set()
    if evidence["matches"]:
        eligible = eligible_group_matches(change.workspace_id, at=at).filter(rule_id__in=execution_ids)
        eligible_ids.update(eligible.values_list("pk", flat=True))
    evidence["eligible"] = sorted(eligible_ids)

    before, active, others = set(), set(), set()
    for pk, rule_id, _, member, group, *_ in evidence["matches"]:
        if rule_id in own:
            before.add((member, group))
        if pk in eligible_ids:
            (active if rule_id in own else others).add((member, group))

    pending, reissued = {}, set()
    if change.intent == "activate":
        after, future, pending = _activation(change, keep, active, evidence, at)
        if change.data.mode == "directory" and before:
            # A new execution can grant the same target immediately. The old
            # execution still records a cutoff for work issued before publication.
            current = {(vid, access, revision) for _, vid, _, _, _, access, revision in evidence["directory"]}
            continuous = {
                (row.verification__membership_id, row.rule__target_id) for row in evidence["matches"]
                if row.rule_id in own and row.rule__target_id in keep
                and (row.verification_id, row.access_revision, row.source_revision) in current
            }
            reissued = (before & after) - continuous
    elif change.intent == "revoke" or change.remove_assignments:
        after, future = set(), set()
    else:
        after, future = before, active

    # Pausing a pending or already masked member need not change any count.
    user_ids = {row.verification__membership__user_id for row in evidence["matches"]}
    user_ids.update(uid for _, uid, _ in evidence.get("linked", ()))
    evidence["paused"] = sorted(IdentityGroupPause.objects.filter(
        workspace_id=change.workspace_id, user_id__in=user_ids,
    ).values_list("user_id", flat=True))
    group_names = WorkspaceGroup.objects.filter(
        workspace_id=change.workspace_id, pk__in=scope.related, kind="custom",
    ).values_list("pk", "name")
    references = sorted(SourceAudience.objects.filter(
        group__group__workspace_id=change.workspace_id, group_id__in=scope.related,
    ).values_list("group_id", "source_id"))
    counts = Counter(gid for gid, _ in references)
    groups = {gid: (name, counts[gid]) for gid, name in group_names}
    if groups.keys() != scope.related:
        raise SsoRejected("identity_groups_changed", 409)
    impact = project_memberships(
        targets=targets, exclusive_only=change.intent == "changeExclusiveSet", before=before, after=after,
        active=active, future=future, others=others, current=scope.current, proposed=scope.proposed,
        pending=pending, reissued=reissued, groups=groups,
    )
    evidence.update(
        executions=executions, owned=sorted(own), references=references,
        pools=sorted((gid, scope.current.get(gid), scope.proposed.get(gid)) for gid in scope.related),
        future=sorted(future), after=sorted(after), reissued=sorted(reissued),
    )
    digest = sha256(json.dumps(evidence, default=str, sort_keys=True).encode()).hexdigest()

    expected = None
    if lock:
        effective, _ = resolve_memberships(future | others, scope.proposed)
        expiries = {row.verification_id: row.verification__expires_at for row in evidence["matches"]}
        expiries.update((vid, expires) for _, vid, _, _, expires, *_ in evidence.get("directory", ()))
        deadlines = [row.valid_until for row in evidence["matches"]]
        deadlines.extend(expiries.values())
        expected = ExpectedMemberships(
            scope.related, after, effective, (before - after) | reissued, min(deadlines, default=None), expiries,
        )
    retention = None
    if change.intent == "deactivate" or (change.intent == "delete" and not change.remove_assignments):
        # Existing assignments keep their original deadlines. Ignore unrelated
        # contributions to the same targets, even from the same exclusive set.
        until = [
            min(row.valid_until, row.verification__expires_at)
            for row in evidence["matches"] if row.rule_id in own
        ]
        retention = {
            "count": impact["members"], "earliest": min(until).isoformat() if until else None,
            "latest": max(until).isoformat() if until else None,
        }
    return ChangePreview(
        [row["groupId"] for row in impact["groups"]], [], impact, digest, retention=retention, expected=expected,
    )
