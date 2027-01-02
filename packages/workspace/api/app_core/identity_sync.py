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

from .identity_contract import SsoRejected, VerifiedIdentity, attribute_value, check_registration
from .identity_groups import prepare_identity_groups, reconcile_identity_groups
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


def _apply(source, registration, item, observation, now, groups):
    key, person, identity, state = item
    changed = apply_subject_status(registration, key, identity, state, enabled=person.enabled,
                                   observed_at=observation.started_at, now=now)
    if identity and person.attributes is not None:
        principal = _profile(source, person, observation.started_at)
        if key not in groups:
            raise SsoRejected("identity_sync_preview_changed", 409)
        reconcile_identity_groups(identity, source, registration, principal, observation, prepared=groups[key])
    if changed:
        IdentityAuditEvent.objects.create(
            action="identity_enabled" if person.enabled else "identity_disabled",
            outcome="success", request_id=observation.request_id, provider_id=registration.pk,
            user_id=identity.user_id if identity else None, identity_id=identity.pk if identity else "",
            revision=source.revision, resource_type="identity_sync", resource_id=str(observation.request_id),
        )


def _plan(batch, source, registration):
    people = {p.subject: p for p in batch.people}
    linked = ExternalIdentity.objects.select_for_update().filter(
        provider_id=source.provider_id, provider_fingerprint=source.fingerprint,
    )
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
    return counts, pending


def _preview_id(source, registration, fingerprint, pending):
    # Include the local identities and status versions, not just the total. A
    # different set of users with the same count must not inherit approval.
    # A same-time suspension can change the plan without advancing observed_at.
    rows = [
        (key, identity.pk if identity else "", str(state.observed_at) if state else "",
         state.enabled if state else None)
        for key, _, identity, state in pending
    ]
    return digest("identity-sync-preview", json.dumps([
        source.revision, registration.access_revision, fingerprint, rows,
    ]))


def reconcile_people(batch: PersonnelBatch, *, apply=False, confirmation=None):
    """Called only by trusted operators. Never create accounts from a feed."""
    try:
        result = _reconcile(batch, apply, confirmation)
        if isinstance(result, dict):
            return result
        # Leave the planning transaction before running CEL. Repeat all checks
        # at commit, including the receipt and the identity behind each subject.
        source, profiles = result
        groups = {
            key: prepare_identity_groups(source, _profile(source, person, batch.observed_at), identity)
            for key, person, identity in profiles
        }
        return _reconcile(batch, apply, confirmation, groups)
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


@transaction.atomic
def _reconcile(batch, apply, confirmation, groups=None):
    from .identity import require_installation

    require_installation()
    registration = IdentityProviderRegistration.objects.select_for_update().filter(pk=batch.provider_id).first()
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
    counts, pending = _plan(batch, source, registration)
    preview = _preview_id(source, registration, fingerprint, pending)
    result = {"requestId": str(batch.request_id), "counts": counts}
    if not apply:
        return {**result, "status": "preview", "confirmation": preview}
    if (batch.kind == "snapshot" or confirmation is not None) and not constant_time_compare(confirmation or "", preview):
        raise SsoRejected("identity_sync_preview_changed", 409)
    if groups is None:
        profiles = [(key, person, identity) for key, person, identity, _ in pending
                    if identity and person.attributes is not None]
        if profiles:
            return source, profiles
        groups = {}
    observation = _Observation(batch.request_id, batch.observed_at)
    for item in pending:
        _apply(source, registration, item, observation, now, groups)
    _, created = IdentitySyncReceipt.objects.get_or_create(
        request_id=batch.request_id,
        defaults={
            "provider": registration, "revision": source.revision, "observed_at": batch.observed_at,
            "kind": batch.kind, "payload_digest": fingerprint, "counts": counts,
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
    return {**result, "status": "completed"}
