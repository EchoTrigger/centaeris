"""Aggregate changes to one rule separately from changes to effective group membership."""
from collections import Counter
from itertools import chain


def resolve_memberships(eligible, pools):
    """Each eligible pair already represents all sources for one member and group."""
    counts = Counter((member, pool) for member, group in eligible if (pool := pools.get(group)))
    blocked = {pair for pair in eligible if counts[pair[0], pools.get(pair[1])] > 1}
    return eligible - blocked, blocked


def _members(pairs):
    return len({member for member, _ in pairs})


def _per_group(pairs):
    return Counter(group for _, group in pairs)


def _distribution(before, after, retained, reissued):
    # Reissuing an assignment both retires the old evidence and creates a new grant.
    return {"added": after - retained, "removed": before - retained, "retained": retained, "reissued": reissued}


def project_memberships(*, targets, exclusive_only, before, after, active, future, others,
                        current, proposed, pending, reissued, groups):
    """Compare assignment and eligible (membership, group) pairs from the same snapshot."""
    previous, was_blocked = resolve_memberships(active | others, current)
    effective, now_blocked = resolve_memberships(future | others, proposed)
    gained = effective - previous
    lost = previous - effective
    conflicts = now_blocked - was_blocked
    resolved = was_blocked & effective

    assigned = before | after
    retained = (before & after) - reissued
    # An unchanged pair cannot be in either the effective or the blocked difference.
    # Count it only if the rule touches it, or the group itself is changing pools.
    scope = {pair for pair in others if pair[1] in targets} if exclusive_only else assigned
    unchanged = scope & previous & effective
    independent = (before - after) & others & unchanged

    related = {group for _, group in chain(gained, lost, was_blocked ^ now_blocked)} - targets
    distributions = [_per_group(pairs) for pairs in (before, after, retained, reissued)]
    effects = {"gained": _per_group(gained), "lost": _per_group(lost), "unchanged": _per_group(unchanged)}
    reasons = {
        "conflicts": _per_group(conflicts), "resolved": _per_group(resolved), "independent": _per_group(independent),
    }
    rows = []
    for group in sorted(targets) + sorted(related):
        name, restricted = groups[group]
        waiting = pending.get(group, ())
        distribution = None
        if group in targets and not exclusive_only:
            distribution = _distribution(*(counts[group] for counts in distributions))
        rows.append({
            "groupId": group, "name": name, "restrictedCount": restricted,
            "relation": "direct" if group in targets else "related",
            "distribution": distribution,
            "effective": {key: counts[group] for key, counts in effects.items()},
            "pending": None if waiting is None else len(waiting),
            **{key: counts[group] for key, counts in reasons.items()},
        })

    return {
        "members": _members(assigned), "assignments": len(assigned),
        "distribution": None if exclusive_only else _distribution(len(before), len(after), len(retained), len(reissued)),
        "effectiveMembersChanged": _members(chain(gained, lost)),
        "pending": None if None in pending.values() else len(set().union(*pending.values())),
        "conflicts": _members(conflicts), "resolved": _members(resolved), "independent": _members(independent),
        "groups": rows,
    }
