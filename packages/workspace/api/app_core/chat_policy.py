"""Resolve workspace and group defaults against today's authorized chat catalog."""
from dataclasses import dataclass, field

from django.db.models import OuterRef, Q, Subquery

from .model_access import selectable_models
from .models import ModelConfig, WorkspaceChatPolicy, WorkspaceMembership, WORKSPACE_ROLES
from .workspace_access import readable_sources_for_memberships


def policy_rows(workspace_id, *, user_id=None):
    rows = WorkspaceChatPolicy.objects.filter(group__workspace_id=workspace_id)
    if user_id is not None:
        rows = rows.filter(
            Q(group__kind="all_members")
            | Q(group__members__workspace_id=workspace_id, group__members__user_id=user_id)
        )
    # Follow the saved family across provider edits. Retain a retired ID for
    # repair instead of mistaking a missing target for an inherited value.
    current = ModelConfig.objects.filter(
        familyId=OuterRef("model_config__familyId"), provider__workspace_id=workspace_id, isCurrent=True,
    ).order_by("-revision").values("pk")[:1]
    result = {}
    for row in rows.select_related("group").annotate(current_id=Subquery(current)).order_by("group_id"):
        row.model_config_id = row.current_id or row.model_config_id
        result[row.group_id] = row
    return result


@dataclass(frozen=True, order=True)
class PolicyIssue:
    code: str
    group_ids: tuple[str, ...]

    def serialize(self):
        return {"code": self.code, "groupIds": list(self.group_ids)}


@dataclass
class ChatSelection:
    model: ModelConfig | None = None
    allow_switch: bool = True
    allow_source_switch: bool = True
    mode: str | None = None
    source_ids: tuple[str, ...] = ()
    unavailable_source_count: int = 0
    issues: set[PolicyIssue] = field(default_factory=set)

    def report(self, code, *rows):
        self.issues.add(PolicyIssue(code, tuple(sorted({row.group_id for row in rows}))))

    @property
    def sources_blocked(self):
        return not self.allow_source_switch and self.unavailable_source_count > 0

    @property
    def blocked(self):
        return self.sources_blocked or any(issue.code != "source_unavailable" for issue in self.issues)

    @property
    def can_choose_alternative(self):
        return self.allow_switch and not self.sources_blocked and all(
            issue.code in {"model_unavailable", "source_unavailable"} for issue in self.issues
        )

    def serialize(self):
        return {
            "modelConfigRef": self.model.pk if self.model else None,
            "allowModelSwitch": self.allow_switch,
            "allowSourceSwitch": self.allow_source_switch,
            "thinkingMode": self.mode,
            "sourceIds": list(self.source_ids),
        }


def _lock_values(row, baseline, models):
    ref = row.model_config_id or (baseline and baseline.model_config_id)
    mode = row.thinking_mode or (baseline and baseline.thinking_mode)
    if not mode and ref in models:
        mode = models[ref].thinkingMode or None
    return ref, mode


def has_overrides(rows):
    return any(row.model_config_id or row.thinking_mode or row.allow_model_switch is not None
               or row.source_ids is not None or row.allow_source_switch is not None for row in rows)


def resolve_policy(rows, models, readable_ids):
    """Use only groups in one audience. Each field inherits independently."""
    result = ChatSelection()
    baseline = next((row for row in rows if row.group.kind == "all_members"), None)
    if baseline and baseline.priority:
        result.report("priority_invalid", baseline)
    if not has_overrides(rows):
        return result

    def pick(name, conflict):
        candidates = [row for row in rows if row != baseline and getattr(row, name) is not None]
        if not candidates:
            return baseline if baseline and getattr(baseline, name) is not None else None
        priority = max(row.priority for row in candidates)
        top = [row for row in candidates if row.priority == priority]
        if any(getattr(row, name) != getattr(top[0], name) for row in top[1:]):
            result.report(conflict, *top)
        return top[0]

    source_locks = [row for row in rows if row.allow_source_switch is False]
    if source_locks:
        result.allow_source_switch = False
        fixed = baseline if baseline in source_locks else source_locks[0]
        sources = fixed if fixed.source_ids is not None else baseline
        binding = sources.source_ids if sources else None
        # Individual group overrides cannot relax a workspace lock. For
        # overlapping groups a single lock wins over adjustable defaults.
        for row in rows if fixed == baseline else source_locks:
            other = row if row.source_ids is not None else baseline
            if not other or other.source_ids is None:
                result.report("sources_required", row)
            elif row.allow_source_switch or other.source_ids != binding:
                result.report("source_lock_conflict", fixed, row)
    else:
        sources = pick("source_ids", "sources_conflict")
    if sources and sources.source_ids is not None:
        result.source_ids = tuple(pk for pk in sources.source_ids if pk in readable_ids)
        result.unavailable_source_count = len(sources.source_ids) - len(result.source_ids)
        if result.unavailable_source_count:
            result.report("source_unavailable", sources)

    # A group may inherit an explicit workspace target. The catalog's size
    # and an overlapping group's target can both change independently.
    for row in rows:
        if row.thinking_mode and not (row.model_config_id or (baseline and baseline.model_config_id)):
            result.report("model_required", row)

    target = pick("model_config_id", "model_conflict")
    mode = pick("thinking_mode", "thinking_mode_conflict")
    pick("allow_model_switch", "switch_conflict")
    locks = [row for row in rows if row.allow_model_switch is False]
    if locks:
        result.allow_switch = False
        fixed = baseline if baseline in locks else locks[0]
        target = fixed if fixed.model_config_id else baseline
        mode = fixed if fixed.thinking_mode else baseline
        binding = _lock_values(fixed, baseline, models)
        peers = rows if fixed == baseline else locks
        for row in peers:
            other = _lock_values(row, baseline, models)
            if not other[0]:
                result.report("model_required", row)
            if row.allow_model_switch or binding != other:
                result.report("lock_conflict", fixed, row)

    if target and target.model_config_id:
        result.model = models.get(target.model_config_id)
        if result.model is None:
            result.report("model_unavailable", target)
    elif not locks and not mode and len(models) == 1:
        result.model = next(iter(models.values()))
    if result.model:
        result.mode = result.model.thinkingMode or None
        if mode and mode.thinking_mode:
            if mode.thinking_mode in result.model.thinkingModes:
                result.mode = mode.thinking_mode
            else:
                result.report("thinking_mode_unsupported", mode, target or mode)
    return result


def sole_chat_model(models):
    # Diagnostic models require explicit selection, even when alone in the catalog.
    options = list(models.filter(provider__isnull=False)[:2])
    return options[0] if len(options) == 1 else None


def member_choices(workspace_id, user_id):
    models = selectable_models(workspace_id, user_id).filter(provider__isnull=False)
    return models, member_sources(workspace_id, user_id)


def member_sources(workspace_id, user_id):
    members = WorkspaceMembership.objects.filter(
        workspace_id=workspace_id, workspace__status="active", user_id=user_id,
        user__is_active=True, role__in=WORKSPACE_ROLES,
    )
    return readable_sources_for_memberships(workspace_id, members).filter(status="ready")


def member_policy(workspace_id, user_id, *, include_sources=True):
    rows = list(policy_rows(workspace_id, user_id=user_id).values())
    if not include_sources:
        # Issue attachments are independent of chat defaults, including unavailable libraries.
        for row in rows:
            row.source_ids = row.allow_source_switch = None
    if not has_overrides(rows):
        return None
    models, sources = member_choices(workspace_id, user_id)
    requested = {pk for row in rows for pk in row.source_ids or ()}
    readable = set(sources.filter(pk__in=requested).values_list("pk", flat=True))
    targets = {row.model_config_id for row in rows if row.model_config_id}
    options = models.in_bulk(targets) if targets else {model.pk: model for model in models[:2]}
    return resolve_policy(rows, options, readable)
