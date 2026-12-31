"""Project assignment and effective membership changes without writing or replaying login attributes."""
from collections import defaultdict
from dataclasses import dataclass
from hashlib import sha256
import json

from django.db.models import F, Q
from django.db.models.functions import Now

from .identity_groups import directory_members, eligible_group_matches, verified_directory_edges
from .models import (
    IdentityGroup, IdentityGroupMatch, IdentityGroupPause, IdentityGroupRule, IdentityGroupVerification,
    WorkspaceMembership,
)


@dataclass(frozen=True)
class ChangePreview:
    affected_group_ids: list[str]
    conflicts: list[dict]
    impact: dict | None = None
    fingerprint: str = ""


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


def directory_verifications(workspace_id, provider_id, directory_group_id):
    edges = verified_directory_edges(provider_id).filter(directorygroup_id=directory_group_id, origin=workspace_id)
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
    members = WorkspaceMembership.all_objects.filter(workspace_id=change.workspace_id).exclude(
        user_id__in=data.excluded_user_ids,
    )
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


def _blocked(pairs, exclusive_sets):
    cohorts = defaultdict(set)
    for member, group in pairs:
        if key := exclusive_sets.get(group):
            cohorts[member, key].add(group)
    return {(member, group) for (member, _), groups in cohorts.items() if len(groups) > 1 for group in groups}


def _counts(groups, before, after, pending, reissued):
    retained = (after & before) - reissued
    added, removed = after - retained, before - retained
    rows = {}
    for gid in sorted(groups):
        waiting = pending.get(gid, ())
        rows[gid] = {"groupId": gid, "added": 0, "retained": 0, "removed": 0,
                     "pending": None if waiting is None else len(waiting)}
    for name, pairs in (("added", added), ("retained", retained), ("removed", removed)):
        for _, group in pairs:
            rows[group][name] += 1
    waiting = None if None in pending.values() else len(set().union(*pending.values()))
    return {
        "members": len({mid for mid, _ in before | after}), "assignments": len(before | after),
        "added": len(added), "retained": len(retained), "removed": len(removed),
        "pending": waiting, "groups": list(rows.values()),
    }


def _activation(change, keep, eligible, evidence):
    data = change.data
    members = _linked_members(change).filter(suspended_at=None)
    evidence["linked"] = sorted(members.values_list("pk", "user_id"))
    linked = {mid for mid, _ in evidence["linked"]}
    if data.mode == "directory":
        verified = directory_verifications(
            change.workspace_id, change.provider_id, data.directory_group_id,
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
        valid_until__gt=Now(), verification__expires_at__gt=Now(),
    ).exclude(stale_evidence(data))
    after = set(survivors.values_list("verification__membership_id", "rule__target_id"))
    retained = defaultdict(set)
    for mid, gid in after:
        retained[gid].add(mid)
    pending = dict.fromkeys(data.group_ids, linked or None)
    for gid, members in retained.items():
        pending[gid] = linked - members
    return after, eligible & after, pending


def project_impact(change, scope, keep, own, *, lock=False):
    """Compare rule contributions separately from access after pause and mutual exclusion."""
    targets = scope.targets
    if lock:
        _lock_members(change, scope.related)

    # A confirmation binds identities, execution rows, proof and deadlines even
    # when the aggregate counts have not changed. Only the digest leaves here.
    # Resolve the bounded workspace execution set once. Joining the definitions
    # against every member can multiply the scan by the number of unrelated rules.
    executions = list(IdentityGroupRule.objects.filter(
        target_id__in=scope.related, definition__workspace_id=change.workspace_id,
    ).values_list("pk", flat=True))
    matches = IdentityGroupMatch.objects.filter(
        rule_id__in=executions,
        verification__membership__workspace_id=change.workspace_id,
        valid_until__gt=Now(), verification__expires_at__gt=Now(),
    )
    evidence = {"matches": sorted(matches.values_list(
        "pk", "rule_id", "verification_id", "verification__membership_id", "rule__target_id",
        "evidence_started_at", "valid_until", "verification__started_at", "verification__expires_at",
        "source_revision", "access_revision", "verification__identity_id", named=True,
    ))}
    eligible_ids = set()
    if evidence["matches"]:
        eligible = eligible_group_matches(change.workspace_id).filter(rule_id__in=executions)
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
        after, future, pending = _activation(change, keep, active, evidence)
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

    was_blocked = _blocked(active | others, scope.current)
    now_blocked = _blocked(future | others, scope.proposed)
    effective = (future | others) - now_blocked
    if change.intent == "changeExclusiveSet":
        targets, before, after = scope.related, others - was_blocked, effective
    evidence["future"] = sorted(future)
    evidence["after"] = sorted(after)
    evidence["blocked"] = sorted(now_blocked)
    evidence["executions"] = sorted(own)
    digest = sha256(json.dumps(evidence, default=str, sort_keys=True).encode()).hexdigest()

    conflicts = now_blocked - was_blocked
    resolved = was_blocked & effective
    affected = targets | {gid for _, gid in conflicts | resolved}
    impact = _counts(targets, before, after, pending, reissued)
    impact.update(
        conflicts=len({mid for mid, _ in conflicts}), resolved=len({mid for mid, _ in resolved}),
        independent=len({mid for mid, _ in (before - after) & others & effective}),
    )
    return ChangePreview(sorted(affected), [], impact, digest)
