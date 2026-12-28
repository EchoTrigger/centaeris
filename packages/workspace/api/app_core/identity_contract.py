"""Data that can cross from a protocol adapter into the account service."""
from dataclasses import dataclass, field
from datetime import datetime
from typing import Annotated, Literal

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from pydantic import Field


ProvisioningMode = Literal["linkOnly", "automatic", "approval"]
AttributePath = Annotated[str, Field(
    min_length=1, max_length=128, pattern=r"^[A-Za-z_][A-Za-z0-9_-]*(\.[A-Za-z_][A-Za-z0-9_-]*){0,7}$",
)]
IdentityAttributeValue = str | int | tuple[str, ...] | tuple[int, ...]


def attribute_value(value: object) -> IdentityAttributeValue | None:
    """Reject a whole attribute if any item is invalid or has a different type."""
    if isinstance(value, str):
        return value if value.strip() and "\x00" not in value else None
    if type(value) is int:
        return value
    if isinstance(value, (list, tuple)) and value:
        if (all(type(item) is int for item in value)
                or all(isinstance(item, str) and item.strip() and "\x00" not in item for item in value)):
            return tuple(value)
    return None


def subject_hint(subject):
    # Leave at least one character hidden even for short subjects.
    return "••••" + subject.strip()[1:][-4:]


def public_identity_label(value, subject, email=""):
    """Keep identifiers out of upstream labels, including those from older bindings."""
    label = value.strip()
    private = {subject.strip().casefold(), email.strip().casefold()}
    if not label or label.casefold() in private:
        return ""
    try:
        validate_email(label)
    except ValidationError:
        rendered = label[:150].strip()
        return "" if rendered.casefold() in private else rendered
    return ""


@dataclass(frozen=True, slots=True)
class IdentitySource:
    provider_id: str
    display_name: str
    protocol: str
    owner: str
    fingerprint: str
    revision: str
    allowed_attributes: frozenset[str] = field(default=frozenset(), repr=False)
    session_lifetime_seconds: int | None = None
    logout_url: str | None = field(default=None, repr=False)
    workspace_ids: tuple[str, ...] | None = None
    show_login_button: bool = True
    provisioning_mode: ProvisioningMode = "linkOnly"
    target_workspace_id: str | None = None


class SsoRejected(Exception):
    def __init__(self, code, status=400):
        self.code = code
        self.status = status


@dataclass(frozen=True, slots=True)
class VerifiedIdentity:
    provider_id: str
    subject: str = field(repr=False)
    display_name: str = field(repr=False)
    capabilities: frozenset[str]
    attributes: tuple[tuple[str, IdentityAttributeValue], ...] = field(default=(), repr=False)
    upstream_session_id: str | None = field(default=None, repr=False)
    authenticated_at: datetime | None = None
    expires_at: datetime | None = None
    eligible_until: datetime | None = None
    email_hint: str = field(default="", repr=False)
    login_name: str = field(default="", repr=False)
    invalid_attributes: frozenset[str] = field(default=frozenset(), repr=False)
    directory_id: str | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class VerifiedLogout:
    """Only adapters that verified issuer, authenticity, audience and time may supply this."""
    provider_id: str
    notification_id: str = field(repr=False)
    upstream_session_id: str | None = field(default=None, repr=False)
    subject: str | None = field(default=None, repr=False)


def check_namespace(registration, provider: IdentitySource):
    if (registration is None or registration.provider_id != provider.provider_id
            or registration.protocol != provider.protocol or registration.owner != provider.owner
            or registration.fingerprint != provider.fingerprint):
        raise SsoRejected("sso_provider_changed", 403)


def check_registration(registration, provider: IdentitySource):
    check_namespace(registration, provider)
    if not registration.enabled:
        raise SsoRejected("sso_provider_unavailable", 404)
