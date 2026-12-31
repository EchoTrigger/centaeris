"""Translate immutable executions and editable candidates to the rule editor."""
from collections import defaultdict
from hashlib import sha256
import json

from django.db.models import Count, Max, Min
from django.db.models.functions import Least, Now

from app_core.identity import configured_sources
from app_core.identity_cel_basic import BasicRule
from app_core.identity_contract import SsoRejected
from app_core.models import (
    DirectoryGroup, IdentityGroupMatch, IdentityGroupRuleDefinition, SourceAudience, WorkspaceGroup,
)


def revision(data):
    return sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _providers(workspace_id):
    sources = {
        source.provider_id: (source, row) for source, row in configured_sources()
        if source.workspace_ids is None or workspace_id in source.workspace_ids
    }
    directories = defaultdict(list)
    for provider_id, group_id, name in DirectoryGroup.objects.filter(
        connection_id__in=sources, connection__managed=True, deleted_at__isnull=True,
    ).order_by("display_name", "pk").values_list("connection_id", "pk", "display_name"):
        directories[provider_id].append({"id": str(group_id), "name": name})
    providers = [
        {"id": key, "displayName": source.display_name, "attributes": sorted(source.allowed_attributes),
         "directoryGroups": directories[key]}
        for key, (source, _) in sorted(sources.items()) if source.allowed_attributes or directories[key]
    ]
    generations = {
        key: [source.revision, row.access_revision if row else 0, row.active_revision if row else source.revision]
        for key, (source, row) in sources.items()
    }
    return providers, generations


def _groups(workspace_id):
    # Preview also checks the revision. Fetch scalar columns instead of building
    # a pair of mutually referenced Django instances for every managed group.
    rows = WorkspaceGroup.objects.filter(workspace_id=workspace_id, kind="custom").annotate(
        manual=Count("members"),
    ).order_by("pk").values_list("pk", "name", "manual", "identity_group__exclusive_set")
    restricted = defaultdict(list)
    for gid, sid in SourceAudience.objects.filter(
        group__group__workspace_id=workspace_id,
    ).order_by("source_id").values_list("group_id", "source_id"):
        restricted[gid].append(sid)
    groups = {}
    for gid, name, manual, exclusive in rows:
        groups[gid] = {
            "id": gid, "name": name, "manualCount": manual, "managed": exclusive is not None,
            "exclusiveSet": exclusive or "", "restrictedCount": len(restricted[gid]),
        }
    return groups, restricted


def _definitions(workspace_id):
    return IdentityGroupRuleDefinition.objects.filter(workspace_id=workspace_id).order_by("pk")


def _revision(workspace_id, providers, generations, groups, restricted):
    # Changes to live evidence are bound separately by each action's impact fingerprint.
    versions = [
        (str(pk), updated.isoformat(), version, state)
        for pk, updated, version, state in _definitions(workspace_id).values_list("pk", "updated_at", "version", "state")
    ]
    return revision([workspace_id, providers, generations, groups, restricted, versions])


def editor_revision(workspace_id):
    return _revision(workspace_id, *_providers(workspace_id), *_groups(workspace_id))


def _retention(workspace_id, groups):
    evidence = IdentityGroupMatch.objects.filter(
        rule__definition__workspace_id=workspace_id, rule__definition__state="inactive",
        verification__membership__workspace_id=workspace_id, rule__target__group__workspace_id=workspace_id,
        valid_until__gt=Now(), verification__expires_at__gt=Now(),
    )
    expiry = Least("valid_until", "verification__expires_at")
    members = Count("verification__membership_id", distinct=True)
    deleted = evidence.filter(rule__definition__deleted_at__isnull=False).values(
        "rule__definition_id", "rule__definition__published_name", "rule__target_id",
    ).annotate(count=members).order_by("rule__definition_id")
    for row in deleted:
        groups[row["rule__target_id"]]["retainedRules"].append({
            "ruleId": str(row["rule__definition_id"]), "name": row["rule__definition__published_name"],
            "count": row["count"],
        })
    return {
        row["rule__definition_id"]: {
            "count": row["count"], "earliest": row["earliest"].isoformat(), "latest": row["latest"].isoformat(),
        }
        for row in evidence.filter(rule__definition__deleted_at=None).values("rule__definition_id").annotate(
            count=members, earliest=Min(expiry), latest=Max(expiry),
        )
    }


def _rule(name, provider_id, groups, mode, conditions, directory, targets, excluded, initial):
    if mode == "directory":
        condition = {"mode": mode, "directoryGroupId": str(directory)}
    elif mode == "advanced":
        condition = {"mode": mode, "expression": conditions["expression"]}
    else:
        condition = {"mode": mode, **conditions}
    return {
        "name": name, "providerId": provider_id, "condition": condition,
        "targets": [
            {"groupId": gid, "exclusiveSet": initial.get(gid, groups.get(gid, {}).get("exclusiveSet", ""))}
            for gid in sorted(targets)
        ],
        "excludedUserIds": sorted(map(str, excluded)),
    }


def _available(provider, draft):
    if not provider:
        return False
    if draft["mode"] == "directory":
        return any(item["id"] == draft["directoryGroupId"] for item in provider["directoryGroups"])
    if draft["mode"] == "basic":
        return all(item["attribute"] in provider["attributes"] for item in draft["conditions"]["conditions"])
    fields = draft.get("referencedAttributes")
    return bool(fields) and set(fields) <= set(provider["attributes"])


def _changed(candidate, published):
    if candidate == published:
        return False
    current = candidate["condition"]
    if not published or current["mode"] != "basic" or published["condition"]["mode"] != "basic":
        return True
    if {**candidate, "condition": published["condition"]} != published:
        return True

    # Keeping an equivalent execution preserves deadlines and can also preserve
    # the prior condition order or single-condition match selector.
    def key(condition):
        return BasicRule(match=condition["match"], conditions=condition["conditions"]).matching_key()

    return key(current) != key(published["condition"])


def catalog(workspace_id):
    providers, generations = _providers(workspace_id)
    groups, restricted = _groups(workspace_id)
    token = _revision(workspace_id, providers, generations, groups, restricted)
    for group in groups.values():
        group["retainedRules"] = []
    retention = _retention(workspace_id, groups)
    summaries, published = [], {}
    available = {provider["id"]: provider for provider in providers}
    for row in _definitions(workspace_id).filter(deleted_at=None).prefetch_related("rules", "exclusions"):
        key, draft = str(row.pk), row.draft
        candidate = _rule(
            row.name, row.provider_id, groups, draft["mode"], draft["conditions"], draft["directoryGroupId"],
            draft["groupIds"], draft["excludedUserIds"], draft.get("initialExclusiveSets", {}),
        )
        executions = list(row.rules.all())
        if executions:
            first = executions[0]
            published[key] = _rule(
                row.published_name, first.provider_id, groups, first.mode, first.conditions, first.directory_group_id,
                (item.target_id for item in executions), (item.user_id for item in row.exclusions.all()), {},
            )
        summaries.append({
            "ruleId": key, "state": row.state, "version": row.version, "rule": candidate,
            "sourceAvailable": _available(available.get(row.provider_id), draft),
            "hasChanges": _changed(candidate, published.get(key)),
            "retained": retention.get(row.pk, {"count": 0, "earliest": None, "latest": None}),
        })
    return {"revision": token, "providers": providers, "groups": list(groups.values()), "rules": summaries}, published


def candidate_draft(workspace_id, rule):
    groups = dict(WorkspaceGroup.objects.filter(
        workspace_id=workspace_id, kind="custom", pk__in=[item.group_id for item in rule.targets],
    ).values_list("pk", "identity_group__exclusive_set"))
    initial = {}
    for target in rule.targets:
        if target.group_id not in groups:
            raise SsoRejected("identity_groups_invalid", 400)
        current = groups[target.group_id]
        if current is not None and current != target.exclusive_set:
            raise SsoRejected("identity_groups_changed", 409)
        if current is None and target.exclusive_set:
            initial[target.group_id] = target.exclusive_set
    condition = rule.condition
    conditions = condition.model_dump(by_alias=True, exclude={"mode", "directory_group_id"})
    if condition.mode == "advanced":
        conditions["policyVersion"] = 1
    return {
        "mode": condition.mode, "conditions": conditions,
        "directoryGroupId": getattr(condition, "directory_group_id", None),
        "groupIds": [item.group_id for item in rule.targets], "initialExclusiveSets": initial,
        "excludedUserIds": [int(key) for key in rule.excluded_user_ids],
    }
