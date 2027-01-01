"""Read rule candidates, published executions and available administration actions."""
from collections import defaultdict
from contextlib import contextmanager
from hashlib import sha256
import json
from uuid import UUID

from django.db.models import Count, Max, Min, Q
from django.db.models.functions import Least

from app_core.identity import configured_sources
from app_core.identity_contract import SsoRejected
from app_core.identity_group_lifecycle import rule_signature, rule_snapshot
from app_core.identity_groups import active_group_matches, eligible_group_matches
from app_core.models import (
    DirectoryGroup, IdentityGroupMatch, IdentityGroupRule, IdentityGroupRuleDefinition, SourceAudience, WorkspaceGroup,
    WorkspaceMembership,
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
        for key, (source, _) in sorted(sources.items())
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
        for pk, updated, version, state in _definitions(workspace_id).values_list(
            "pk", "updated_at", "version", "state",
        )
    ]
    return revision([workspace_id, providers, generations, groups, restricted, versions])


def editor_revision(workspace_id):
    return _revision(workspace_id, *_providers(workspace_id), *_groups(workspace_id))


class _Catalog:
    def __init__(self, workspace_id, at):
        self.workspace_id = workspace_id
        self.at = at
        providers, generations = _providers(workspace_id)
        self.groups, restricted = _groups(workspace_id)
        self.revision = _revision(workspace_id, providers, generations, self.groups, restricted)
        self.providers = {item["id"]: item for item in providers}
        self.usable = {
            key: item for key, item in self.providers.items()
            if (item["attributes"] or item["directoryGroups"]) and generations[key][0] == generations[key][2]
        }

    def group_option(self, gid):
        # A draft may still reference a manual group that no longer exists.
        return {"id": gid, "name": self.groups[gid]["name"] if gid in self.groups else gid}

    def creation(self, group=None):
        if group and group["manualCount"]:
            reason = "manualMembers"
        elif not self.usable:
            reason = "providerUnavailable"
        else:
            return {"availableActions": ["create"], "blockedActions": []}
        return {"availableActions": [], "blockedActions": [{"action": "create", "reason": reason}]}

    def source(self, row):
        provider = self.providers.get(row.provider_id)
        status = _source_status(provider, row.draft)
        if status == "available" and row.provider_id not in self.usable:
            status = "providerUnavailable"
        return {
            "id": row.provider_id, "displayName": provider["displayName"] if provider else row.provider_id,
            "status": status,
        }


@contextmanager
def _read(workspace_id):
    # The revision, action matrix and group counts must describe the same snapshot.
    with rule_snapshot() as at:
        yield _Catalog(workspace_id, at)


_EMPTY = {"count": 0, "earliest": None, "latest": None}


def _retention(data, definitions, *, group_id=None):
    evidence = IdentityGroupMatch.objects.filter(
        rule__definition__in=definitions, rule__definition__state="inactive",
        verification__membership__workspace_id=data.workspace_id, rule__target__group__workspace_id=data.workspace_id,
        valid_until__gt=data.at, verification__expires_at__gt=data.at,
    )
    if group_id:
        evidence = evidence.filter(rule__target_id=group_id)
    expiry = Least("valid_until", "verification__expires_at")
    return {
        row["rule__definition_id"]: {
            "count": row["count"], "earliest": row["earliest"].isoformat(), "latest": row["latest"].isoformat(),
        }
        for row in evidence.values("rule__definition_id").annotate(
            count=Count("verification__membership_id", distinct=True), earliest=Min(expiry), latest=Max(expiry),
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


def _source_status(provider, draft):
    if not provider:
        return "providerUnavailable"
    if draft["mode"] == "directory":
        if all(item["id"] != draft["directoryGroupId"] for item in provider["directoryGroups"]):
            return "directoryUnavailable"
    else:
        if draft["mode"] == "basic":
            fields = {item["attribute"] for item in draft["conditions"]["conditions"]}
        else:
            fields = set(draft.get("referencedAttributes", ()))
        if not fields or not fields.issubset(provider["attributes"]):
            return "attributeUnavailable"
    return "available"


def _actions(data, row, status, retained):
    if row.deleted_at:
        return ["revoke"], []
    allowed, blocked = [], []
    actions = ["test", "deactivate"] if row.state == "active" else ["edit", "test", "activate", "delete"]
    if row.state == "inactive" and retained:
        actions.insert(-1, "revoke")
    for action in actions:
        if action == "edit" and not (row.provider_id in data.usable or (not row.version and data.usable)):
            blocked.append({"action": action, "reason": status})
        elif action in ("test", "activate") and status != "available":
            blocked.append({"action": action, "reason": status})
        else:
            allowed.append(action)
    return allowed, blocked


def _publication(row, executions):
    if not row.version:
        return "neverPublished"
    draft = row.draft
    if (not executions or row.name != row.published_name
            or set(draft["groupIds"]) != {rule.target_id for rule in executions}
            or set(draft["excludedUserIds"]) != {item.user_id for item in row.exclusions.all()}):
        return "changed"
    # A publication has one program across all its targets. Use the writer's
    # comparison so equivalent basic conditions keep the same publication state.
    first = executions[0]
    current = rule_signature(first.mode, first.conditions, first.directory_group_id)
    proposed = rule_signature(draft["mode"], draft["conditions"], draft["directoryGroupId"])
    return "unchanged" if first.provider_id == row.provider_id and current == proposed else "changed"


def _versions(data, row):
    draft = row.draft
    candidate = _rule(
        row.name, row.provider_id, data.groups, draft["mode"], draft["conditions"], draft["directoryGroupId"],
        draft["groupIds"], draft["excludedUserIds"], draft.get("initialExclusiveSets", {}),
    )
    executions = list(row.rules.all())
    if not executions:
        return candidate, None
    first = executions[0]
    return candidate, _rule(
        row.published_name, first.provider_id, data.groups, first.mode, first.conditions, first.directory_group_id,
        (item.target_id for item in executions), (item.user_id for item in row.exclusions.all()), {},
    )


def _summary(data, row, retained):
    source = data.source(row)
    allowed, blocked = _actions(data, row, source["status"], retained["count"])
    executions = list(row.rules.all())
    return {
        "ruleId": str(row.pk), "name": row.name, "publishedName": row.published_name or None, "state": row.state,
        "version": row.version, "publication": _publication(row, executions), "source": source,
        "candidateTargets": [data.group_option(gid) for gid in sorted(row.draft["groupIds"])],
        "publishedTargets": [data.group_option(gid) for gid in sorted(rule.target_id for rule in executions)],
        "retained": retained, "availableActions": allowed, "blockedActions": blocked,
    }


def index(workspace_id):
    with _read(workspace_id) as data:
        rows = _definitions(workspace_id).filter(deleted_at=None)
        retained = _retention(data, rows)
        rules = [
            _summary(data, row, retained.get(row.pk, _EMPTY))
            for row in rows.prefetch_related("rules", "exclusions")
        ]
        return {"revision": data.revision, "rules": rules, **data.creation()}


def details(workspace_id, rule_id):
    try:
        if str(UUID(rule_id)) != rule_id:
            return None
    except ValueError:
        return None
    with _read(workspace_id) as data:
        rows = _definitions(workspace_id).filter(deleted_at=None, pk=rule_id)
        row = rows.prefetch_related("rules", "exclusions").first()
        if not row:
            return None
        candidate, published = _versions(data, row)
        retained = _retention(data, rows).get(row.pk, _EMPTY)
        referenced = {
            rule["condition"]["directoryGroupId"] for rule in (candidate, published)
            if rule and rule["condition"]["mode"] == "directory"
        }
        directories = data.providers.get(row.provider_id, {}).get("directoryGroups", ())
        return {
            "revision": data.revision, "summary": _summary(data, row, retained),
            "candidate": candidate, "published": published, "canChangeProvider": not row.version,
            "directoryGroups": [item for item in directories if item["id"] in referenced],
        }


def options(workspace_id):
    with _read(workspace_id) as data:
        return {
            "revision": data.revision, "providers": list(data.usable.values()), "targets": list(data.groups.values()),
            "limits": {"targets": 100, "exclusions": 100, "executions": 512},
        }


def _condition_text(draft, directories):
    if draft["mode"] == "advanced":
        yield draft["conditions"]["expression"]
    elif draft["mode"] == "directory":
        yield directories.get(draft["directoryGroupId"], "")
    else:
        yield draft["conditions"]["match"]
        for term in draft["conditions"]["conditions"]:
            yield term["attribute"]
            yield term["operator"]
            yield ", ".join(json.dumps(value, ensure_ascii=False) for value in term["values"])


def search_rules(workspace_id, payload):
    with _read(workspace_id) as data:
        if payload.revision != data.revision:
            return None
        query = payload.query.strip().casefold()
        directories = {
            item["id"]: item["name"] for provider in data.providers.values() for item in provider["directoryGroups"]
        }
        rows = _definitions(workspace_id).filter(deleted_at=None).values_list("pk", "draft")
        return {
            "revision": data.revision,
            "ruleIds": [
                str(pk) for pk, draft in rows
                if any(query in text.casefold() for text in _condition_text(draft, directories))
            ],
        }


def _links(data, group_id):
    # Restrict both versions: the candidate may now point at a different group.
    published = IdentityGroupRule.objects.filter(target_id=group_id).values("definition_id")
    definitions = _definitions(data.workspace_id).filter(
        Q(draft__groupIds__contains=[group_id]) | Q(pk__in=published),
    )
    group_retained = _retention(data, definitions, group_id=group_id)
    current = definitions.filter(deleted_at=None)
    rule_retained = _retention(data, current)
    live, pending = [], []
    for row in current.prefetch_related("rules", "exclusions"):
        summary = _summary(data, row, rule_retained.get(row.pk, _EMPTY))
        relations = []
        if group_id in row.draft["groupIds"]:
            relations.append("candidateTarget")
        if any(target["id"] == group_id for target in summary["publishedTargets"]):
            relations.append("publishedTarget")
        if row.pk in group_retained:
            relations.append("retainedAssignment")
        items = live if "publishedTarget" in relations else pending
        items.append({
            "kind": "rule", "summary": summary, "relations": relations,
            "retained": group_retained.get(row.pk, _EMPTY),
        })
    deleted = [
        {"kind": "deletedRetention", "ruleId": str(pk), "name": name,
         "retained": group_retained[pk], "availableActions": ["revoke"]}
        for pk, name in definitions.filter(deleted_at__isnull=False, pk__in=group_retained).values_list(
            "pk", "published_name",
        )
    ]
    return live + pending + deleted


def _counts(data, group):
    gid = group["id"]
    if not group["managed"]:
        count = WorkspaceMembership.objects.filter(workspace_id=data.workspace_id, workspace_groups=gid).count()
        return {"effectiveCount": count, "conflictCount": 0, "conflicts": []}
    members = "verification__membership_id"
    current = active_group_matches(data.workspace_id, at=data.at).filter(rule__target_id=gid)
    effective = current.values(members).distinct()
    result = {"effectiveCount": effective.count(), "conflictCount": 0, "conflicts": []}
    if not group["exclusiveSet"]:
        return result

    # A group can be supported by multiple sources. Count distinct members, not
    # proofs, and include only the specific executions that blocked these members.
    eligible = eligible_group_matches(data.workspace_id, at=data.at)
    blocked = eligible.filter(rule__target_id=gid).values(members).difference(effective)
    result["conflictCount"] = blocked.count()
    if result["conflictCount"]:
        conflicts = defaultdict(list)
        rows = eligible.filter(
            rule__target__exclusive_set=group["exclusiveSet"], verification__membership_id__in=blocked,
        ).values_list("rule__target_id", "rule__definition_id", "rule__definition__published_name")
        for target, rule_id, name in rows.distinct().order_by("rule__target_id", "rule__definition_id"):
            conflicts[target].append({"ruleId": str(rule_id), "name": name})
        result["conflicts"] = [
            {"group": data.group_option(target), "rules": rules} for target, rules in conflicts.items()
        ]
    return result


def group_rules(workspace_id, group_id):
    with _read(workspace_id) as data:
        group = data.groups.get(group_id)
        if not group:
            return None
        actions = data.creation(group)
        if group["managed"]:
            actions["availableActions"].append("changeExclusiveSet")
        return {
            "revision": data.revision, "group": group, "links": _links(data, group_id),
            **actions, **_counts(data, group),
        }


def _exclusion_status(row, actions, user_id):
    if row.deleted_at:
        return "unavailable"
    excluded = row.draft["excludedUserIds"]
    if user_id in excluded:
        return "excluded"
    if len(excluded) >= 100:
        return "limitReached"
    if "deactivate" in actions:
        return "deactivateFirst"
    return "available" if "edit" in actions else "unavailable"


def member_rules(workspace_id, group_id, membership_id):
    with _read(workspace_id) as data:
        member = WorkspaceMembership.objects.filter(workspace_id=workspace_id, pk=membership_id).first()
        if not member or group_id not in data.groups:
            return None
        matches = active_group_matches(workspace_id, at=data.at).filter(
            verification__membership_id=membership_id, rule__target_id=group_id,
        ).values("rule__definition_id").annotate(expires=Min(Least("valid_until", "verification__expires_at")))
        expiry = {item["rule__definition_id"]: item["expires"] for item in matches}
        sources = []
        for row in _definitions(workspace_id).filter(pk__in=expiry):
            source = data.source(row)
            allowed, _ = _actions(data, row, source["status"], retained=True)
            sources.append({
                "ruleId": str(row.pk), "name": row.published_name,
                "state": "deletedRetention" if row.deleted_at else row.state,
                # A stale candidate cannot invalidate the effective source we just observed.
                "source": {**source, "status": "available"}, "expiresAt": expiry[row.pk].isoformat(),
                "availableActions": allowed, "exclusionStatus": _exclusion_status(row, allowed, member.user_id),
            })
        return {
            "revision": data.revision, "groupId": group_id, "membershipId": membership_id,
            "userId": str(member.user_id), "sources": sources,
        }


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
