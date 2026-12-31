"""Apply verified personnel updates without treating an incomplete page as a roster."""
from dataclasses import dataclass
from datetime import datetime
import json
from typing import Literal
from uuid import UUID

from django.db import transaction
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator
from pydantic.alias_generators import to_camel

from .identity_contract import IdentitySource, SsoRejected, VerifiedIdentity, attribute_value, check_registration
from .identity_group_plan import PlanChanged, prepare_plan
from .identity_groups import reconcile_identity_groups, revoke_identity_matches
from .identity_provisioning import subject_digest
from .login_sessions import absolute_deadline, digest
from .models import (
    BrowserLoginSession, DirectoryConnection, ExternalIdentity, IdentityApplication, IdentityAuditEvent,
    IdentityGroupVerification, IdentityProviderRegistration, IdentitySubjectState, IdentitySyncReceipt,
    WorkspaceMembership,
)
from .sso_config import provider_for


class _Record(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", alias_generator=to_camel, hide_input_in_errors=True)


class Person(_Record):
    subject: str = Field(min_length=1, max_length=255, repr=False)
    enabled: bool
    # An absent profile is only a status signal. An explicit empty profile
    # removes matches when the authoritative record lacks the required fields.
    attributes: dict | None = Field(default=None, max_length=32, repr=False)

    @model_validator(mode="after")
    def valid_subject(self):
        if not self.subject.strip() or "\x00" in self.subject or (not self.enabled and self.attributes is not None):
            raise ValueError("invalid_person")
        return self


class PersonnelBatch(_Record):
    request_id: UUID
    provider_id: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")
    observed_at: AwareDatetime
    kind: Literal["snapshot", "delta", "partial"]
    people: list[Person] = Field(repr=False)

    @model_validator(mode="after")
    def distinct_subjects(self):
        if len({p.subject for p in self.people}) != len(self.people):
            raise ValueError("duplicate_subject")
        return self

    def fingerprint(self):
        canonical = json.dumps(self.model_dump(mode="json", by_alias=True), sort_keys=True,
                               allow_nan=False, separators=(",", ":"))
        return digest("identity-sync", canonical)


@dataclass(frozen=True)
class _Observation:
    request_id: UUID
    started_at: datetime
    actor_id: None = None


def _profile(source, person, observed_at):
    values, invalid = [], set()
    for path, raw in person.attributes.items():
        value = attribute_value(raw)
        if value is None:
            invalid.add(path)
        else:
            values.append((path, value))
    return VerifiedIdentity(source.provider_id, person.subject, "", frozenset(),
                            attributes=tuple(values), invalid_attributes=frozenset(invalid),
                            authenticated_at=observed_at)


def _disable(identity, now):
    # Retain the original membership and manual grants. A subsequent admission
    # may restore access, but cannot restore the authority of old credentials.
    BrowserLoginSession.objects.filter(external_identity_id=identity.pk).delete()
    WorkspaceMembership.all_objects.filter(
        user_id=identity.user_id, provisioned_by=identity.pk, suspended_at__isnull=True,
    ).update(suspended_at=now, revoked_at=now)
    revoke_identity_matches(identity, None)
    IdentityGroupVerification.objects.filter(identity=identity).update(expires_at=now, revoked_at=now)


def apply_subject_status(registration, key, identity, state, *, enabled, observed_at, now):
    """Apply an explicit status under the provider lock from either personnel writer."""
    changed = not state or state.enabled != enabled
    if not state:
        state = IdentitySubjectState(provider=registration, subject_digest=key)
    if changed and (not enabled or state.pk):
        state.changed_at = now
    state.observed_at = observed_at
    state.enabled = enabled
    state.save()
    if not enabled:
        IdentityApplication.objects.filter(provider=registration, subject_digest=key).delete()
        if identity:
            _disable(identity, now)
    elif identity and changed:
        WorkspaceMembership.all_objects.filter(
            user_id=identity.user_id, provisioned_by=identity.pk, suspended_at__isnull=False,
        ).update(suspended_at=None)
    return changed


def _apply(source, registration, item, observation, now, plan):
    key, person, identity, state = item
    changed = apply_subject_status(registration, key, identity, state, enabled=person.enabled,
                                   observed_at=observation.started_at, now=now)
    if identity and person.attributes is not None:
        principal = _profile(source, person, observation.started_at)
        reconcile_identity_groups(identity, source, registration, principal, observation, plan=plan)
    if changed:
        IdentityAuditEvent.objects.create(
            action="identity_enabled" if person.enabled else "identity_disabled",
            outcome="success", request_id=observation.request_id, provider_id=registration.pk,
            user_id=identity.user_id if identity else None, identity_id=identity.pk if identity else "",
            revision=source.revision, resource_type="identity_sync", resource_id=str(observation.request_id),
        )


def _plan(batch, source, registration, *, lock):
    people = {p.subject: p for p in batch.people}
    linked = ExternalIdentity.objects.filter(
        provider_id=source.provider_id, provider_fingerprint=source.fingerprint,
    )
    if lock:
        linked = linked.select_for_update()
    if batch.kind != "snapshot":
        linked = linked.filter(subject__in=people)
    identities = {item.subject: item for item in linked.order_by("pk")}
    inferred = set()
    if batch.kind == "snapshot":
        for subject, identity in identities.items():
            # The snapshot says nothing about users who joined after its cutoff.
            if subject not in people and identity.created_at <= batch.observed_at:
                inferred.add(subject)
                people[subject] = Person(subject=subject, enabled=False)
    subjects = {subject_digest(source.provider_id, subject): person for subject, person in people.items()}
    states = {row.subject_digest: row for row in IdentitySubjectState.objects.filter(
        provider=registration, subject_digest__in=subjects,
    )}
    cutoff = IdentitySyncReceipt.objects.filter(
        provider=registration, kind="snapshot",
    ).order_by("-observed_at").values_list("observed_at", flat=True).first()
    counts = {"suspend": 0, "restore": 0, "refresh": 0, "ignored": 0}
    pending = []
    for key, person in sorted(subjects.items()):
        state = states.get(key)
        identity = identities.get(person.subject)
        # Equal timestamps are common with second-resolution feeds. An explicit
        # suspension wins a tie. Only a strictly newer enable can reverse it.
        latest = max(filter(None, (cutoff, state.observed_at if state else None)), default=None)
        explicit_stop = not person.enabled and person.subject not in inferred
        if ((latest and batch.observed_at < latest)
                or (batch.observed_at == latest and (not explicit_stop or (state and not state.enabled)))
                or (batch.kind == "partial" and person.enabled)):
            counts["ignored"] += 1
            continue
        if person.attributes is not None and person.attributes.keys() - source.allowed_attributes:
            raise SsoRejected("identity_attribute_unavailable")
        if not person.enabled and (not state or state.enabled):
            counts["suspend"] += 1
        elif person.enabled and state and not state.enabled:
            counts["restore"] += 1
        else:
            counts["refresh"] += 1
        pending.append((key, person, identity, state))
    # Keep ignored subjects in the binding snapshot. A newer status may make a
    # pending item disappear without authorizing a change to the identity it targets.
    bindings = {
        key: (identity.pk, identity.user_id)
        for key, person in subjects.items() if (identity := identities.get(person.subject))
    }
    return counts, pending, bindings


def _preview_id(source, registration, fingerprint, pending):
    # Include the local identities and status versions, not just the total. A
    # different set of users with the same count must not inherit approval.
    # A same-time suspension can change the plan without advancing observed_at.
    rows = [
        (key, identity.pk if identity else "", identity.user_id if identity else None, str(state.observed_at) if state else "",
         state.enabled if state else None)
        for key, _, identity, state in pending
    ]
    return digest("identity-sync-preview", json.dumps([
        source.revision, registration.access_revision, fingerprint, rows,
    ]))


def reconcile_people(batch: PersonnelBatch, *, apply=False, confirmation=None):
    """Called only by trusted operators. Never create accounts from a feed."""
    try:
        return _reconcile(batch, apply, confirmation)
    except SsoRejected as error:
        if apply:
            # Record only the public reason after the failed transaction rolls back.
            provider = IdentityProviderRegistration.objects.filter(pk=batch.provider_id).first()
            IdentityAuditEvent.objects.create(
                action="identity_sync_failed", outcome="rejected", reason_code=error.code,
                request_id=batch.request_id, provider_id=provider.pk if provider else "",
                resource_type="identity_sync", resource_id=str(batch.request_id),
            )
        raise


@dataclass(frozen=True, slots=True, repr=False)
class _BatchPlan:
    source: IdentitySource
    registration: IdentityProviderRegistration
    fingerprint: str
    pending: list
    preview: str
    counts: dict[str, int]
    now: datetime
    bindings: dict[str, tuple[str, int]]

    def check_scope(self, original):
        if (self.source != original.source or self.registration.access_revision != original.registration.access_revision
                or self.bindings != original.bindings):
            raise SsoRejected("identity_sync_preview_changed", 409)


def _read_batch(batch, apply, confirmation, *, lock):
    from .identity import require_installation

    require_installation()
    registrations = IdentityProviderRegistration.objects.filter(pk=batch.provider_id)
    registration = (registrations.select_for_update() if lock else registrations).first()
    source = provider_for(batch.provider_id).source
    check_registration(registration, source)
    if registration.active_revision != source.revision:
        raise SsoRejected("identity_provider_changed", 409)
    fingerprint = batch.fingerprint()
    receipt = IdentitySyncReceipt.objects.filter(request_id=batch.request_id).first()
    if receipt:
        if not constant_time_compare(receipt.payload_digest, fingerprint):
            raise SsoRejected("identity_sync_conflict", 409)
        return {"requestId": str(receipt.pk), "status": "completed", "counts": receipt.counts}
    if apply:
        directory = DirectoryConnection.objects.filter(provider=registration).first()
        if directory and directory.managed:
            raise SsoRejected("identity_sync_directory_managed", 409)
        if directory and directory.managed_at and batch.observed_at <= directory.managed_at:
            # An uncommitted command must not outlive a change of personnel writer.
            raise SsoRejected("identity_sync_expired", 409)
    now = timezone.now()
    if batch.observed_at > now:
        raise SsoRejected("identity_sync_time_invalid")
    if ((batch.kind == "snapshot" or (batch.kind == "delta" and any(item.enabled for item in batch.people)))
            and absolute_deadline(source, batch.observed_at) <= now):
        raise SsoRejected("identity_sync_expired")
    counts, pending, bindings = _plan(batch, source, registration, lock=lock)
    preview = _preview_id(source, registration, fingerprint, pending)
    result = {"requestId": str(batch.request_id), "counts": counts}
    if not apply:
        return {**result, "status": "preview", "confirmation": preview}
    if (batch.kind == "snapshot" or confirmation is not None) and not constant_time_compare(confirmation or "", preview):
        raise SsoRejected("identity_sync_preview_changed", 409)
    return _BatchPlan(source, registration, fingerprint, pending, preview, counts, now, bindings)


def _reconcile(batch, apply, confirmation):
    # Status-only and partial updates never require a working CEL runtime.
    if not apply or batch.kind == "partial" or not any(p.attributes is not None for p in batch.people):
        return _commit(batch, apply, confirmation, None, {})
    original = None
    for _ in range(2):
        candidate = _read_batch(batch, apply, confirmation, lock=False)
        if not isinstance(candidate, _BatchPlan):
            return candidate
        if original is None:
            original = candidate
        else:
            candidate.check_scope(original)
        plans = {}
        for key, person, identity, state in candidate.pending:
            if identity and person.attributes is not None:
                principal = _profile(candidate.source, person, batch.observed_at)
                plans[key] = prepare_plan(
                    principal, candidate.source, identity.user_id,
                    restore_identity=identity.pk if state and not state.enabled else None,
                )
        try:
            return _commit(batch, apply, confirmation, candidate, plans)
        except PlanChanged:
            continue
    raise SsoRejected("identity_sync_preview_changed", 409)


@transaction.atomic
def _commit(batch, apply, confirmation, candidate, plans):
    current = _read_batch(batch, apply, confirmation, lock=True)
    if not isinstance(current, _BatchPlan):
        return current
    if candidate is not None:
        current.check_scope(candidate)
        if candidate.preview != current.preview:
            raise PlanChanged()
    source, registration = current.source, current.registration
    observation = _Observation(batch.request_id, batch.observed_at)
    for item in current.pending:
        _apply(source, registration, item, observation, current.now, plans.get(item[0]))
    _, created = IdentitySyncReceipt.objects.get_or_create(
        request_id=batch.request_id,
        defaults={
            "provider": registration, "revision": source.revision, "observed_at": batch.observed_at,
            "kind": batch.kind, "payload_digest": current.fingerprint, "counts": current.counts,
        },
    )
    if not created:
        # A different provider may have claimed this request ID concurrently.
        raise SsoRejected("identity_sync_conflict", 409)
    IdentityAuditEvent.objects.create(
        action="identity_sync_completed", outcome="success", request_id=batch.request_id,
        provider_id=source.provider_id, revision=source.revision, resource_type="identity_sync",
        resource_id=str(batch.request_id),
    )
    return {"requestId": str(batch.request_id), "counts": current.counts, "status": "completed"}
